class GatewayError(Exception):
    def __init__(self, message, status=400, code="invalid_request_error", headers=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.headers = headers or {}


def require(condition, message):
    if not condition:
        raise GatewayError(message)
