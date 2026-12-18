import json
from typing import Any

import requests
from jupyterhub.app import JupyterHub
from jupyterhub.auth import Authenticator
from jupyterhub.handlers.base import BaseHandler
from jupyterhub.handlers.login import LogoutHandler
from jupyterhub.spawner import Spawner
from jupyterhub.user import User
from traitlets import Unicode, default

from . import constants


class MagpiePermissionException(Exception):
    """Exception used to indicate user does not have appropriate Magpie permissions."""


class MagpieLogoutHandler(LogoutHandler):
    """Logout Handler that also logs the user out of magpie when logging out of jupyterhub."""

    async def handle_logout(self) -> None:
        """Logout of Magpie."""
        cookies = {key: morsel.coded_value for key, morsel in self.request.cookies.items()}
        signout_url = self.authenticator.magpie_url.rstrip("/") + "/signout"
        response = requests.get(
            signout_url,
            cookies=cookies,
            headers={"Host": self.authenticator.public_fqdn},
        )
        if response.ok and "Set-Cookie" in response.headers:
            self.set_header("Set-Cookie", response.headers["Set-Cookie"])


class MagpieAuthenticator(Authenticator):
    """Authenticate to JupyterHub using Magpie.

    To use this authenticator, set the following parameters in the `jupyterhub_config.py` file:
     - c.JupyterHub.authenticator_class = 'jupyterhub_magpie_authenticator.MagpieAuthenticator'
     - c.MagpieAuthenticator.magpie_url = "magpie:2000" # url where magpie is running (does not need to be public)
     - c.MagpieAuthenticator.public_fqdn = "www.example.com"  # fqdn of server where magpie is running

    Setting `enable_auth_state` will enable jupyterhub to store the user's magpie cookies. This will allow the
    `refresh_user` method to periodically check whether the user is still authorized and will attempt to log them
    out of jupyterhub if not.
    These cookie values will also be available in the spawned jupyterlab server by accessing the `MAGPIE_COOKIES`
    environment variable. This variable will contain a JSON object where keys are the cookie names and values are the
    cookie content.

    If `enable_auth_state` is set, then you may also be interested in setting the `refresh_pre_spawn` and
    `auth_refresh_age` variables. See the jupyterhub documentation for more details.

    The `manage_groups` attribute tells Jupyterhub that the Authenticator can set group memberships based on
    the values returned by the `authenticate` method. This is True by default for this Authenticator. This is
    required to be True in order to enforce resource limits on containers based on group membership.

    The `manage_roles` attribute tells Jupyterhub that the Authenticator can set user roles based on the
    values returned by the `authenticate` method. This is True by default for this Authenticator. This is
    required to be True in order to enforce permissions set by Magpie. Do not set this to False in a
    production environment. If set to False, users will not be assigned many of the scopes they require to
    interact with Jupyterhub.

    The `reset_managed_roles_on_startup` attribute tells Jupyterhub that the Hub should reset the user
    roles when the hub restarts. This is True by default for this Authenticator.
    """

    default_provider = "ziggurat"
    magpie_url = Unicode(
        default_value="http://magpie:2001",
        config=True,
        help="Magpie endpoint to signin to",
    )
    public_fqdn = Unicode(
        default_value=constants.BIRDHOUSE_FQDN_PUBLIC,
        config=True,
        help="Public fully qualified domain name. Used to set the magpie login cookie.",
    )

    # The following values override defaults in the Authenticator base class.
    # See the Authenticator documentation for more details:
    # https://jupyterhub.readthedocs.io/en/latest/reference/api/auth.html#jupyterhub.auth.Authenticator

    @default("manage_groups")
    def _default_manage_groups(self) -> bool:
        return True

    @default("manage_roles")
    def _default_manage_roles(self) -> bool:
        return True

    @default("reset_managed_roles_on_startup")
    def _default_reset_managed_roles_on_startup(self) -> bool:
        return True

    @default("enable_auth_state")
    def _default_enable_auth_state(self) -> bool:
        return constants.JUPYTERHUB_CRYPT_KEY_IS_SET

    @default("refresh_pre_spawn")
    def _default_refresh_pre_spawn(self) -> bool:
        return constants.JUPYTERHUB_CRYPT_KEY_IS_SET

    @default("auth_refresh_age")
    def _default_auth_refresh_age(self) -> int:
        return constants.JUPYTERHUB_AUTHENTICATOR_REFRESH_AGE

    @default("allow_all")
    def _default_allow_all(self) -> bool:
        """
        Allow all users who can authenticate through Magpie to log in to JupyterHub.

        This allows us to manage users on Magpie without having to also update the
        JupyterHub database manually to match Magpie permissions.

        Note that users on the blocked_users list will still be denied even though
        they can authenticate through Magpie.
        """
        return True

    @default("blocked_users")
    def _default_blocked_users(self) -> set[str]:
        """Block user with known hardcoded public password or non real Jupyter users."""
        return {"authtest", "anonymous"}

    def get_handlers(self, app: JupyterHub) -> list[tuple[str, type[BaseHandler]]]:
        """Return any custom handlers the authenticator needs to register."""
        return [("/logout", MagpieLogoutHandler)]

    async def load_managed_roles(self) -> list[dict]:
        """Load roles managed by authenticator."""
        if constants.JUPYTERHUB_CRYPT_KEY_IS_SET:
            # Allow users to access their own auth_state in order to get their own magpie cookie
            # See https://github.com/jupyterhub/jupyterhub/issues/3588 for details
            return [
                {
                    "name": "server",
                    "description": "Allows parties to start and stop user servers",
                    "scopes": [
                        "access:servers!user",
                        "read:users:activity!user",
                        "users:activity!user",
                        "admin:auth_state!user",
                    ],
                },
            ]
        return []

    def __get_magpie_permissions(self, magpie_cookies: dict[str, str]) -> dict[str, Any]:
        """Return the user's permissions for the Jupyter service on Magpie."""
        permissions_url = (
            self.magpie_url.rstrip("/")
            + f"/users/current/services/{constants.JUPYTER_SERVICE_NAME}/resources?inherited=true&resolve=true"
        )
        response = requests.get(permissions_url, cookies=magpie_cookies)
        if not response.ok:
            raise MagpiePermissionException("Unable to query Magpie user permissions")
        return response.json()

    def __user_roles(self, magpie_permissions: dict[str, Any]) -> list[dict] | None:
        """Return a list of roles derived from the service level permissions on Magpie."""
        roles = [
            {
                "name": "user",
                "description": "User Role for accessing auth_state via API",
                "scopes": [
                    # these scopes are the "self" scope without "access:servers!user"
                    # and "servers!user" which will be optionally added in the spawn-server
                    "users!user",
                    "tokens!user",
                ],
            }
        ]
        if constants.JUPYTERHUB_CRYPT_KEY_IS_SET:
            # Allow users to access their own auth_state in order to get their own magpie cookie
            # See https://github.com/jupyterhub/jupyterhub/issues/3588 for details
            roles[0]["scopes"].append("admin:auth_state!user")
        access = False
        for permission in magpie_permissions["service"]["permissions"]:
            if permission["name"] == "access" and permission["access"] == "allow":
                access = True
            elif permission["name"] == "admin" and permission["access"] == "allow":
                roles.append(
                    {
                        "name": "jupyterhub-admin",
                        "description": "Give full admin (super-user) access",
                        "scopes": ["admin-ui", "admin:users", "admin:servers", "admin:groups"],
                    }
                )
            elif permission["name"] == "spawn" and permission["access"] == "allow":
                roles.append(
                    {
                        "name": "spawn-server",
                        "description": "Give permission to spawn own server",
                        "scopes": ["access:servers!user", "servers!user"],
                    }
                )
        if not access:
            raise MagpiePermissionException("User is not permitted to login to Jupyterhub.")
        return roles

    def __group_roles(self, magpie_permissions: dict[str, Any]) -> dict[str, str]:
        """Return a list of roles derived from the (directory) resource permissions on Magpie."""
        roles = []
        for resource in magpie_permissions["service"]["resources"].values():
            name = resource["resource_name"]
            access = 0
            for permission in resource["permissions"]:
                if permission["name"] == "read" and permission["access"] == "allow":
                    access |= 1
                elif permission["name"] == "readwrite" and permission["access"] == "allow":
                    access |= 2
            if access:
                perm = "rw" if access >> 1 else "ro"
                roles.append(
                    {
                        "name": f"access-group-dir-{name}-{perm}",
                        "description": f"Give {perm} permission to access directory '{name}'",
                        "scopes": [f"custom:birdhouse:{perm}!group={name}"],
                    }
                )
        return roles

    async def authenticate(self, handler: BaseHandler, data: dict) -> dict[str, Any] | None:
        """Authenticate a user with login form data."""
        signin_url = self.magpie_url.rstrip("/") + "/signin"
        userdata_url = self.magpie_url.rstrip("/") + "/users/current"

        post_data = {
            "user_name": data["username"],
            "password": data["password"],
            "provider_name": self.default_provider,
        }
        response = requests.post(signin_url, data=post_data)
        if response.ok:
            for cookie in response.cookies:
                handler.set_cookie(
                    name=cookie.name,
                    value=cookie.value,
                    domain=self.public_fqdn,
                    expires=cookie.expires,
                    path=cookie.path,
                    secure=cookie.secure,
                )
            magpie_cookies = response.cookies.get_dict()
            userdata_response = requests.get(userdata_url, cookies=magpie_cookies)
            if not userdata_response.ok:
                return None
            userdata = userdata_response.json()
            user_info = {"name": userdata["user"]["user_name"]}
            if self.manage_groups:
                user_info["groups"] = userdata["user"]["group_names"]
            if self.enable_auth_state:
                user_info["auth_state"] = {"magpie_cookies": magpie_cookies}
            try:
                magpie_permissions = self.__get_magpie_permissions(magpie_cookies)
                user_roles = self.__user_roles(magpie_permissions)
                group_roles = self.__group_roles(magpie_permissions)
                if self.manage_roles:
                    user_info["roles"] = user_roles + group_roles
            except MagpiePermissionException:
                return None
            return user_info

    async def refresh_user(self, user: User, handler: BaseHandler | None = None) -> bool:
        """Refresh auth data for a given user."""
        auth_state = await user.get_auth_state()
        if auth_state is None or not self.enable_auth_state:
            # MagpieAuthenticator is not configured to re-check user authorization or the auth state
            # has not been persisted to the database yet.
            return True
        cookies = auth_state.get("magpie_cookies")
        if cookies:
            try:
                magpie_permissions = self.__get_magpie_permissions(cookies)
                self.__user_roles(magpie_permissions)
            except MagpiePermissionException:
                pass
            else:
                return True
        if handler:
            handler.clear_login_cookie()
        return False

    async def pre_spawn_start(self, user: User, spawner: Spawner) -> None:
        """Call before spawning a user's server."""
        auth_state = await user.get_auth_state()
        if auth_state is None:
            # MagpieAuthenticator is not configured to store user authorization data or the auth state
            # has not been persisted to the database yet.
            return
        spawner.environment["MAGPIE_COOKIES"] = json.dumps(auth_state.get("magpie_cookies"))
