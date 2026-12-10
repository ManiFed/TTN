"""ASCOM Alpaca error numbers the simulated devices raise."""

NOT_IMPLEMENTED = 0x400         # 1024
INVALID_VALUE = 0x401           # 1025
VALUE_NOT_SET = 0x402           # 1026
NOT_CONNECTED = 0x407           # 1031
INVALID_WHILE_PARKED = 0x408    # 1032
INVALID_WHILE_SLAVED = 0x409    # 1033
INVALID_OPERATION = 0x40B       # 1035
ACTION_NOT_IMPLEMENTED = 0x40C  # 1036
SEESTAR_CAPTURE_ACTIVE = 0x4FF  # 1279, the Seestar driver's "capture is active"


class AlpacaError(Exception):
    """An error returned to the client in the Alpaca envelope, not as HTTP."""

    def __init__(self, number: int, message: str):
        super().__init__(message)
        self.number = int(number)
        self.message = message
