class GatewayError(Exception):
    def __init__(self, message, status=400, code="invalid_request_error"):
        super().__init__(message)
        self.status = status
        self.code = code


def require(condition, message):
    if not condition:
        raise GatewayError(message)
