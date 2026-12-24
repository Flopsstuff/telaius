"""Expected failures of the library, so nothing below main() calls sys.exit.

Each class carries a short `code` that stays stable for machine-readable interfaces
(CLI --json, the MCP server), independent of the message text. A message may name a file or
device for the local user; `public` is the same reason without it, for what an MCP client sees.
"""
import errno

# What an MCP client sees, in tool errors and in a call's status.json: `<code>: <reason>`.
CODES = ("invalid_input", "policy_denied", "modem_busy", "modem_not_ready", "call_not_found", "contact_not_found",
         "internal_error")


class TelaiusError(Exception):
    code = "error"

    def __init__(self, message, public=None):
        super().__init__(message)
        self.public = public


class ConfigError(TelaiusError):
    code = "config_error"


class ConfigFileError(ConfigError):
    """The config file itself cannot be read; the message names its path."""

    def __init__(self, message, public="the config file cannot be read"):
        super().__init__(message, public)


class ModemNotFound(TelaiusError):
    code = "modem_not_found"


class ModemBusy(TelaiusError):
    code = "modem_busy"


class ModemNotReady(TelaiusError):
    code = "modem_not_ready"


class PolicyDenied(TelaiusError):
    code = "policy_denied"


class XaiError(TelaiusError):
    code = "xai_error"


class CallNotFound(TelaiusError):
    code = "call_not_found"


class ContactNotFound(TelaiusError):
    code = "contact_not_found"


RENAMED = {ConfigError.code: "invalid_input", ModemNotFound.code: "modem_not_ready"}


def public_error(error, log="the log"):
    """`<code>: <reason>` for `error` without file system paths or the text of unexpected
    exceptions; the full error belongs in `log`."""
    if isinstance(error, TelaiusError):
        code = RENAMED.get(error.code, error.code)
        if code not in CODES:
            return f"internal_error: {error.public or f'the request failed ({error.code})'}; see {log}"
        if isinstance(error, ConfigFileError):
            return f"{code}: {error.public}; see {log}"
        return f"{code}: {error.public or error}"
    if isinstance(error, OSError):  # includes usb.core.USBError; its text may name a device or file
        reason = errno.errorcode.get(error.errno, type(error).__name__) if error.errno else type(error).__name__
        return f"modem_not_ready: the modem cannot be reached ({reason}); see {log}"
    return f"internal_error: the call failed ({type(error).__name__}); see {log}"
