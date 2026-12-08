"""Integration aliases for the internal direct HTTP client."""
from .client import ThinQApi, ThinQAPIErrorCodes, ThinQAPIException
from .device_inventory import parse_device_inventory
# Codes that only the account owner can clear. Each one starts a reauthentication
# flow instead of a setup retry: a new token, or terms accepted in the LG ThinQ app,
# is the only fix, so retrying on a timer would just spend API calls.
AUTH_ERROR_CODES = frozenset({ThinQAPIErrorCodes.INVALID_TOKEN,
    ThinQAPIErrorCodes.INVALID_TOKEN_AGAIN, ThinQAPIErrorCodes.NOT_FOUND_TOKEN,
    ThinQAPIErrorCodes.NOT_ACCEPTABLE_TERMS})


def auth_failure_key(code: str) -> str:
    """Return the translation key that tells the user what to fix."""
    if code == ThinQAPIErrorCodes.NOT_ACCEPTABLE_TERMS:
        return "terms_not_accepted"
    return "auth_failed"


class ThinQGuardedApi(ThinQApi):
    """Retain successful GETs for HA response actions and inventory reconciliation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.inventory = None
        self.device_metadata = {}
        self.profiles = {}
        self.states = {}
        self.command_listeners = {}
        self.denied_areas: set[str] = set()
        self.on_scope_change = None

    async def async_get_device_list(self, *args, **kwargs):
        result = await super().async_get_device_list(*args, **kwargs)
        parsed = parse_device_inventory(result)
        if parsed is None:
            raise ValueError("Invalid LG device inventory")
        self.inventory = parsed
        self.device_metadata = {d["deviceId"]: d["deviceInfo"] for d in result}
        return result

    async def async_get_device_profile(self, device_id, *args, **kwargs):
        result = await super().async_get_device_profile(device_id, *args, **kwargs)
        if not isinstance(result, dict):
            raise ValueError("Invalid LG profile")
        self.profiles[device_id] = result
        return result

    async def async_get_device_status(self, device_id, *args, **kwargs):
        result = await super().async_get_device_status(device_id, *args, **kwargs)
        self.states[device_id] = result
        return result

    async def async_post_device_control(self, device_id, payload, *args, **kwargs):
        # Observe existing platform commands as well as the explicit combo action.
        listeners = tuple(self.command_listeners.get(device_id, ()))
        for listener in listeners:
            listener("sending", payload, None)
        try:
            result = await super().async_post_device_control(device_id, payload, *args, **kwargs)
        except Exception as exc:
            for listener in listeners:
                listener("failed", payload, str(getattr(exc, "code", type(exc).__name__)))
            raise
        for listener in listeners:
            listener("accepted", payload, None)
        return result

    @staticmethod
    def api_area(endpoint: str) -> str:
        """Name the API area of an endpoint, without its device ID."""
        if endpoint.startswith("devices/energy/"):
            return "energy"
        if endpoint.endswith("/control"):
            return "control"
        if endpoint.startswith(("push", "event")):
            return "subscription"
        if endpoint.startswith(("client", "route")):
            return "mqtt"
        return "status"

    async def async_request(self, method, endpoint, **kwargs):
        # 1309 means the token lacks the feature this endpoint needs. Track it per
        # area so a later success in that area, with a new token, clears it again.
        area = self.api_area(endpoint)
        try:
            result = await super().async_request(method, endpoint, **kwargs)
        except ThinQAPIException as exc:
            if exc.code == ThinQAPIErrorCodes.NOT_ALLOWED_API_AGAIN:
                self._scope_result(area, denied=True)
            raise
        self._scope_result(area, denied=False)
        return result

    def _scope_result(self, area: str, *, denied: bool) -> None:
        if denied == (area in self.denied_areas):
            return
        if denied:
            self.denied_areas.add(area)
        else:
            self.denied_areas.discard(area)
        if self.on_scope_change is not None:
            self.on_scope_change(sorted(self.denied_areas))
