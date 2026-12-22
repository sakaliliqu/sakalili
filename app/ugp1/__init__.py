"""UGP1 安全加密对外输出协议（接收端，本地命名管道）。

源码来自 ``UGP1_MiniReceiver_Demo``，只把 ``openssl_crypto`` 改成包内相对导入。
``bin/libcrypto-3.dll`` 与本包一起分发；打包时请把 ``app/ugp1/bin`` 作为数据目录带上。
"""

from .secure_ipc import (
    MSG_CLIENT_AUTH,
    MSG_ENCRYPTED_DATA,
    MSG_HEARTBEAT,
    MSG_SERVER_FINISH,
    MSG_SERVER_HELLO,
    AuthError,
    SecureIpcClient,
    SecureIpcError,
    SecureIpcServer,
    derive_pipe_name,
    validate_pipe_name,
)

__all__ = [
    "AuthError",
    "SecureIpcClient",
    "SecureIpcError",
    "SecureIpcServer",
    "MSG_SERVER_HELLO",
    "MSG_CLIENT_AUTH",
    "MSG_SERVER_FINISH",
    "MSG_ENCRYPTED_DATA",
    "MSG_HEARTBEAT",
    "derive_pipe_name",
    "validate_pipe_name",
]
