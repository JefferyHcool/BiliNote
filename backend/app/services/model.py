
import hashlib
import os
import threading
import time


from app.db.model_dao import insert_model, get_all_models, get_model_by_provider_and_name, delete_model
from app.db.provider_dao import get_enabled_providers
from app.enmus.exception import ProviderErrorEnum
from app.exceptions.provider import ProviderError
from app.gpt.gpt_factory import GPTFactory
from app.gpt.provider.OpenAI_compatible_provider import OpenAICompatibleProvider
from app.models.model_config import ModelConfig
from app.services.provider import ProviderService
from app.utils.logger import get_logger
from app.utils.security import public_error

logger=get_logger(__name__)

# /models 是外部 HTTP 调用（默认 15s 超时），设置页每次进入都会打好几次；
# 加一层短 TTL 缓存，避免弱网下页面像卡死，同时不长时间掩盖配置变更。
_MODEL_LIST_TTL = float(os.getenv("MODEL_LIST_CACHE_TTL", "60"))
_model_list_cache: dict[str, tuple[float, dict]] = {}
_model_list_lock = threading.Lock()


def _cache_key(provider: dict) -> str:
    """供应商地址/密钥一变，缓存自动失效。"""
    seed = f"{provider.get('id')}|{provider.get('base_url')}|{provider.get('api_key') or ''}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _cache_get(key: str):
    with _model_list_lock:
        entry = _model_list_cache.get(key)
    if not entry:
        return None
    ts, value = entry
    if time.time() - ts > _MODEL_LIST_TTL:
        with _model_list_lock:
            _model_list_cache.pop(key, None)
        return None
    return value


def _cache_put(key: str, value: dict) -> None:
    if _MODEL_LIST_TTL <= 0:
        return
    with _model_list_lock:
        if len(_model_list_cache) > 64:
            _model_list_cache.clear()
        _model_list_cache[key] = (time.time(), value)


class ModelService:

    @staticmethod
    def _build_model_config(provider: dict) -> ModelConfig:
        return ModelConfig(
            api_key=provider["api_key"],
            base_url=provider["base_url"],
            provider=provider["name"],
            model_name='',
            name=provider["name"],
        )

    @staticmethod
    def get_model_list(provider_id: int, verbose: bool = False):
        provider = ProviderService.get_provider_by_id(provider_id)
        if not provider:
            return []

        try:
            config = ModelService._build_model_config(provider)
            gpt = GPTFactory().from_config(config)
            models = gpt.list_models()
            if verbose:
                logger.debug("[%s] 模型列表: %s", provider['name'], models)
            return models
        except Exception as e:
            logger.warning("[%s] 获取模型失败: %s", provider['name'], e)
            return []

    @staticmethod
    def get_all_models(verbose: bool = False):
        try:
            raw_models = get_all_models()
            if verbose:
                logger.debug("所有模型列表: %s", raw_models)
            return ModelService._format_models(raw_models)
        except Exception as e:
            logger.warning("获取所有模型失败: %s", e)
            return []
    @staticmethod
    def get_all_models_safe(verbose: bool = False):
        try:
            raw_models = get_all_models()
            if verbose:
                logger.debug("所有模型列表: %s", raw_models)
            return ModelService._format_models(raw_models)
        except Exception as e:
            logger.warning("获取所有模型失败: %s", e)
            return []
    @staticmethod
    def _format_models(raw_models: list) -> list:
        """
        格式化模型列表
        """
        formatted = []
        for model in raw_models:
            formatted.append({
                "id": model.get("id"),
                "provider_id": model.get("provider_id"),
                "model_name": model.get("model_name"),
                "created_at": model.get("created_at", None),  # 如果有created_at字段
            })
        return formatted
    @staticmethod
    def get_enabled_models_by_provider(provider_id: str|int,):
        from app.db.model_dao import get_enabled_models_by_provider as dao_enabled

        # 真正按「供应商已启用」过滤（models 表没有 enabled 列），
        # 与 get_all_models() 的口径保持一致。
        return dao_enabled(provider_id)
    @staticmethod
    def get_all_models_by_id(provider_id: str, verbose: bool = False):
        """拉取某供应商的可选模型列表，用于设置页下拉。

        历史坑（issue #417）：旧实现对 get_model_list 的返回值直接取 `.data`，但
        get_model_list 在 /models 调用失败时会吞掉异常返回 `[]`，于是 `[].data`
        触发 AttributeError，又被这里的 except 吞成 `[]` —— 最终接口返回
        `{"code":0,"msg":"success","data":[]}`，把「DeepSeek /models 取不到」伪装成
        成功的空列表，用户完全看不到原因。

        现在：
          1. 直接捕获 /models 的真实异常（不再二次吞）；
          2. normalize_models 兼容 SyncPage / list / dict，绝不再 `.data` 崩；
          3. 动态拿不到（失败或空）时退回内置已知清单，保证下拉非空；
          4. 仍然为空且确有报错时，把报错带回去（前端可提示，不再假装成功）。
        """
        from app.services.model_fallback import (
            builtin_fallback_models,
            normalize_models,
            as_model_dicts,
        )

        provider = ProviderService.get_provider_by_id(provider_id)
        if not provider:
            logger.warning(f"[{provider_id}] 供应商不存在")
            return {"models": []}

        key = _cache_key(provider)
        cached = _cache_get(key)
        if cached is not None:
            return cached

        models: list = []
        error: str | None = None
        try:
            config = ModelService._build_model_config(provider)
            gpt = GPTFactory().from_config(config)
            models = normalize_models(gpt.list_models())
            if verbose:
                logger.debug("[%s] 动态模型列表: %s", provider['name'], models)
        except Exception as e:
            error = str(e)
            logger.warning(f"[{provider['name']}] 动态获取模型失败，尝试回退内置清单: {e}")

        if not models:
            fallback = builtin_fallback_models(provider)
            if fallback:
                logger.info(f"[{provider['name']}] /models 为空，回退内置清单: {fallback}")
                models = as_model_dicts(fallback, owned_by=provider.get("name", ""))

        result = {"models": models}
        if not models and error:
            # 既没动态结果也没兜底清单：把真实报错带回去，别再伪装成功
            result["error"] = public_error(Exception(error), "获取模型列表失败")
        elif models:
            logger.info(f"[{provider['name']}] 获取模型成功，共 {len(models)} 个")
            # 只缓存成功结果：把失败也缓存会让用户改完配置后仍看到旧错误
            _cache_put(key, result)
        return result
    @staticmethod
    def connect_test(id: str, model: str | None = None) -> bool:
        """连通性测试：发一条最小化 chat completion。

        model 优先级：
          1. 调用方显式传入（前端可在「模型选择」UI 里挑一个再测）
          2. DB 中该 provider 已保存的第一个模型
          3. 都没有 → 抛错让用户先加一个模型
        """
        provider = ProviderService.get_provider_by_id(id)
        if not provider:
            raise ProviderError(
                code=ProviderErrorEnum.NOT_FOUND.code,
                message=ProviderErrorEnum.NOT_FOUND.message,
            )
        if not provider.get('api_key'):
            # 之前复用 NOT_FOUND，用户在设置页看到「供应商不存在/未保存」会一脸问号
            raise ProviderError(
                code=ProviderErrorEnum.WRONG_PARAMETER.code,
                message=f"「{provider.get('name') or provider['id']}」还没有填写 API Key，请先补全再测试",
            )

        if not model:
            saved_models = ModelService.get_enabled_models_by_provider(provider["id"])
            if not saved_models:
                raise ProviderError(
                    code=ProviderErrorEnum.WRONG_PARAMETER.code,
                    message="请先为该供应商添加至少一个模型再测试连通性",
                )
            model = saved_models[0]["model_name"]

        ok = OpenAICompatibleProvider.test_connection(
            api_key=provider.get('api_key'),
            base_url=provider.get('base_url'),
            model=model,
        )
        if ok:
            return True
        raise ProviderError(
            code=ProviderErrorEnum.WRONG_PARAMETER.code,
            message=ProviderErrorEnum.WRONG_PARAMETER.message,
        )



    @staticmethod
    def delete_model_by_id( model_id: int) -> bool:
        try:
            delete_model(model_id)
            return True
        except Exception as e:
            logger.warning("[%s] 删除模型失败: %s", model_id, e)
            return False
    @staticmethod
    def add_new_model(provider_id: int, model_name: str) -> bool:
        try:
            # 先查供应商是否存在
            provider = ProviderService.get_provider_by_id(provider_id)
            if not provider:
                logger.warning("供应商ID %s 不存在，无法添加模型", provider_id)
                return False

            # 查询是否已存在同名模型
            existing = get_model_by_provider_and_name(provider_id, model_name)
            if existing:
                logger.info("模型 %s 已存在于供应商ID %s 下，跳过插入", model_name, provider_id)
                return False

            # 插入模型
            insert_model(provider_id=provider_id, model_name=model_name)
            logger.info("模型 %s 已成功添加到供应商ID %s", model_name, provider_id)
            return True
        except Exception as e:
            logger.error("添加模型失败: %s", e)
            return False

if __name__ == '__main__':
    # 单个 Provider 测试
    logger.info("models: %s", ModelService.get_model_list(1, verbose=True))

    # 所有 Provider 模型测试
    # print(ModelService.get_all_models(verbose=True))
