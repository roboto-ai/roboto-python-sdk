# 0.72.0
## Features Added
  - `ApiScope.DevicesCreate` (`"devices.create"`) lets a restricted access token create devices, but not read, update or delete them. `ApiScope.minimal_uploader()` does not include it: pass `ApiScope.minimal_uploader() | {ApiScope.DevicesCreate}` for an uploader that registers new devices.
  - `Token.set_api_scopes` replaces the scopes of a token already issued, keeping its secret and expiry. Devices and actions cannot call it.

