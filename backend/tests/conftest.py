"""pytest 全局配置：清理用例注入的假模块，避免污染其他用例。

背景：
    有些用例为了脱离重依赖（chromadb / yt_dlp / torch），会在**模块导入期**
    往 sys.modules 里塞假模块（"app"、"app.models.transcriber_model"、"PIL" 等），
    并且不清理。pytest 是单进程跑全部用例的，于是后面真正 `import app.*` 的用例
    会拿到一个空壳模块，报 `cannot import name 'X' from '...' (unknown location)`。

做法：
    收集阶段结束后，把「没有真实来源（无 __file__/__spec__）」的 app* 占位模块弹出，
    让后续导入回到真实包。已经 exec 过的被测算例模块持有的是对象引用，不受影响。
"""
import sys

# 这些前缀下只允许存在真实模块；假模块一律清掉
_GUARDED_PREFIXES = ("app", "PIL", "ffmpeg")


def _is_stub(module) -> bool:
    return getattr(module, "__file__", None) is None and getattr(module, "__spec__", None) is None


def pytest_collection_finish(session):  # noqa: ARG001 - pytest hook 签名固定
    for name, module in list(sys.modules.items()):
        if not name.split(".")[0] in _GUARDED_PREFIXES:
            continue
        if _is_stub(module):
            sys.modules.pop(name, None)
