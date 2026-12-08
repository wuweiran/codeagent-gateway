"""Small terminal presentation helpers; no third-party dependencies."""
import logging
import os
import sys


def configure_output():
    """Use UTF-8 for Windows console and redirected CLI output before argparse."""
    if sys.platform != 'win32':
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is not None:
            reconfigure(encoding='utf-8', errors='backslashreplace')


def supports_color(stream):
    if not stream.isatty() or 'NO_COLOR' in os.environ or os.environ.get('TERM') == 'dumb':
        return False
    if os.name == 'nt':
        # Enable ANSI on Windows consoles; fall back to plain text on older hosts.
        try:
            import ctypes
            import msvcrt
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            handle = msvcrt.get_osfhandle(stream.fileno())
            mode = wintypes.DWORD()
            return bool(kernel.GetConsoleMode(handle, ctypes.byref(mode)) and
                        kernel.SetConsoleMode(handle, mode.value | 4))
        except (OSError, ValueError, AttributeError):
            return False
    return True


def styled(text, color, stream=None):
    stream = stream or sys.stdout
    return f'\033[{color}m{text}\033[0m' if supports_color(stream) else text


def status(label, message, color='36'):
    print(f'{styled(label, color)}  {message}', flush=True)


class ConsoleFormatter(logging.Formatter):
    def format(self, record):
        label = {'DEBUG': '调试', 'INFO': '信息', 'WARNING': '警告', 'ERROR': '错误'}.get(record.levelname, record.levelname)
        color = '31' if record.levelno >= logging.ERROR else '33' if record.levelno >= logging.WARNING else '36'
        return f'{self.formatTime(record, "%H:%M:%S")} {styled(label, color, sys.stderr):s}  {record.getMessage()}'


def configure_logging(debug=False):
    handler = logging.StreamHandler()
    handler.setFormatter(ConsoleFormatter())
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO, handlers=[handler], force=True)


def error_text(error):
    descriptions = {
        'upstream_error': '上游服务返回错误',
        'upstream_connection_error': '无法连接上游服务，请检查公司网络、代理和证书',
        'region_detection_failed': '无法连接推理服务，请检查公司网络',
        'model_route_error': '模型路由配置不可用，请刷新模型列表',
        'model_not_found': '未找到该模型，请刷新模型列表并核对模型 ID',
        'login_required': '需要登录，请运行 codeagent-gateway start',
        'rate_limit_error': '当前并发请求已满，请稍后重试',
        'internal_error': '网关发生内部错误',
    }
    description = descriptions.get(error.code)
    return f'{description} [{error.code}]：{error}' if description else str(error)
