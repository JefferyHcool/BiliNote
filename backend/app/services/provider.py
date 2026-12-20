import uuid as _uuid

from fastapi.encoders import jsonable_encoder

from app.db.models.providers import Provider
from app.db.provider_dao import (
    insert_provider,
    get_all_providers,
    get_provider_by_name,
    get_provider_by_id,
    update_provider,
    delete_provider, get_enabled_providers,
)
from app.gpt.gpt_factory import GPTFactory
from app.models.model_config import ModelConfig
from app.utils.logger import get_logger
from app.utils.security import UnsafeUrlError, assert_http_url

logger = get_logger(__name__)


class ProviderService:

    @staticmethod
    def serialize_provider(row: Provider) -> dict:
        if not row:
            return None
        row = ProviderService.provider_to_dict(row)
        return {
            "id": row.get("id"),
            "name": row.get("name"),
            "logo": row.get("logo"),
            "type":row.get("type"),
            "enabled": row.get("enabled"),
            "base_url": row.get("base_url"),
            "api_key": row.get("api_key"),
            "created_at": jsonable_encoder(row.get("created_at")),
            # "name": row[1],
            # "logo": row[2],
            # "type": row[3],
            # "api_key": row[4],
            # "base_url": row[5],
            # "enabled": row[6],
            # "created_at": row[7],
        }
    @staticmethod
    def serialize_provider_safe(row: Provider) -> dict:
        if not row:
            return None
        row = ProviderService.provider_to_dict(row)

        return {
            "id": row.get("id"),
            "name": row.get("name"),
            "logo": row.get("logo"),
            "type":row.get("type"),
            "enabled": row.get("enabled"),
            "base_url": row.get("base_url"),
            "api_key":  ProviderService.mask_key(row.get("api_key")),
            "created_at": jsonable_encoder(row.get("created_at")),

            # "id": row[0],
            # "name": row[1],
            # "logo": row[2],
            # "type": row[3],
            # "api_key": ProviderService.mask_key(row[4]),
            # "base_url": row[5],
            # "enabled": row[6],
            # "created_at": row[7],
        }
    @staticmethod
    def mask_key(key: str) -> str:
        if not key or len(key) < 8:
            return '*' * len(key)
        return key[:4] + '*' * (len(key) - 8) + key[-4:]
    @staticmethod
    def add_provider( name: str, api_key: str, base_url: str, logo: str, type_: str, enabled: int = 1):
        try:
            # 内置供应商（type='built-in'）只能由 seed 流程写入；API 创建一律落到 'custom'，
            # 否则历史上出现过批量伪内置脏数据
            if type_ != 'custom':
                type_ = 'custom'
            existing = get_provider_by_name(name)
            if existing is not None:
                raise ValueError(f'供应商名称已存在: {name}')
            # base_url 会由后端发起真实请求（connect_test / models.list），
            # 必须校验协议并挡住云元数据地址，避免被当成 SSRF 跳板
            base_url = ProviderService.validate_base_url(base_url)
            id = str(_uuid.uuid4()).lower()
            logo = 'custom'
            return insert_provider(id, name, api_key, base_url, logo, type_, enabled)
        except Exception as  e:
            logger.error('创建供应商失败: %s', e)
            raise

    @staticmethod
    def validate_base_url(base_url: str) -> str:
        """校验供应商 API 地址：http(s)、无凭据、非元数据地址。允许私网（本地 Ollama）。"""
        value = str(base_url or "").strip().rstrip("/")
        try:
            return assert_http_url(value, allow_private=True)
        except UnsafeUrlError as e:
            raise ValueError(f"API 地址不合法：{e}") from e

    @staticmethod
    def provider_to_dict(p: Provider):
        return {
            "id": p.id,
            "name": p.name,
            "logo": p.logo,
            "type": p.type,
            "api_key": p.api_key,
            "base_url": p.base_url,
            "enabled": p.enabled,
            "created_at": p.created_at,
        }
    @staticmethod
    def get_all_providers():
        rows = get_all_providers()
        if rows is None:
            return []

        return [ProviderService.serialize_provider(row) for row in rows] if rows else []
    @staticmethod
    def get_all_providers_safe():
        rows = get_all_providers()
        # 注意：这里必须用 *_safe 序列化，否则会把明文 api_key 直接回给前端
        return [ProviderService.serialize_provider_safe(row) for row in rows] if rows else []
    @staticmethod
    def get_provider_by_name(name: str):
        row = get_provider_by_name(name)
        return ProviderService.serialize_provider(row)

    @staticmethod
    def get_provider_by_id(id: str):  # 已改为 str 类型
        row = get_provider_by_id(id)
        return ProviderService.serialize_provider(row)

    @staticmethod
    def get_provider_by_id_safe(id: str):  # 已改为 str 类型
        row = get_provider_by_id(id)
        return ProviderService.serialize_provider_safe(row)
            # all_models.extend(provider['models'])

    @staticmethod
    def update_provider(id: str, data: dict)->str | None:
        try:
            # 过滤掉空值
            filtered_data = {k: v for k, v in data.items() if v is not None and k != 'id'}
            # 防御掩码污染：前端展示时 api_key 被 mask_key() 处理过（如 a92f****...2d3a），
            # 如果用户未重新输入直接保存，带星号的值不应覆盖原 key。
            if 'api_key' in filtered_data and '*' in str(filtered_data.get('api_key', '')):
                filtered_data.pop('api_key')
            if 'base_url' in filtered_data:
                filtered_data['base_url'] = ProviderService.validate_base_url(filtered_data['base_url'])
            # 只记录字段名，绝不把 api_key 打进日志
            logger.info(
                "更新供应商 id=%s 字段=%s", id,
                [k for k in filtered_data if k != 'api_key'] + (["api_key"] if 'api_key' in filtered_data else []),
            )
            update_provider(id, **filtered_data)
            # 获取更新后的供应商信息
            updated_provider = get_provider_by_id(id)
            if updated_provider is None:
                return None
            return {
                'id': id,
                'enabled': updated_provider.enabled,
            }

        except ValueError as e:
            logger.warning('更新供应商参数非法: %s', e)
            raise
        except Exception as e:
            logger.error('更新模型供应商失败：%s', e)
            return None

    @staticmethod
    def delete_provider(id: str):
        return delete_provider(id)
