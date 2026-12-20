from typing import Optional
from fastapi import APIRouter, Path
from pydantic import BaseModel, Field

from app.services.model import ModelService
from app.utils.response import ResponseWrapper as R
from app.utils.security import public_error
from app.services.provider import ProviderService

router = APIRouter()


#  新增 type 字段
class ProviderRequest(BaseModel):
    name: str = Field(max_length=120)
    api_key: str = Field(max_length=512)
    base_url: str = Field(max_length=512)
    logo: Optional[str] = Field(default=None, max_length=512)
    type: str = Field(max_length=32)


class TestRequest(BaseModel):
    id: str = Field(max_length=200)
    # 可选：指定用哪个 model 跑连通性测试；不传则用该 provider 在 DB 里的第一个模型
    model: Optional[str] = Field(default=None, max_length=200)


class ProviderUpdateRequest(BaseModel):
    id: str = Field(max_length=200)
    name: Optional[str] = Field(default=None, max_length=120)
    api_key: Optional[str] = Field(default=None, max_length=512)
    base_url: Optional[str] = Field(default=None, max_length=512)
    logo: Optional[str] = Field(default=None, max_length=512)
    type: Optional[str] = Field(default=None, max_length=32)
    enabled: Optional[int] = Field(default=None, ge=0, le=1)


@router.post("/add_provider")
def add_provider(data: ProviderRequest):
    try:
        res = ProviderService.add_provider(
            name=data.name,
            api_key=data.api_key,
            base_url=data.base_url,
            logo=data.logo,
            type_=data.type
        )
        return R.success(msg='添加模型供应商成功', data=res)
    except ValueError as e:
        # 参数类错误（重名、地址非法）可以原样提示
        return R.error(msg=str(e))
    except Exception as e:
        return R.error(msg=public_error(e, '添加模型供应商失败'))


@router.get("/get_all_providers")
def get_all_providers():
    try:
        res = ProviderService.get_all_providers_safe()
        return R.success(data=res)
    except Exception as e:
        return R.error(msg=public_error(e, '获取供应商失败'))


@router.get("/get_provider_by_id/{id}")
def get_provider_by_id(id: str = Path(..., max_length=200)):
    try:
        res = ProviderService.get_provider_by_id_safe(id)
        return R.success(data=res)
    except Exception as e:
        return R.error(msg=public_error(e, '获取供应商失败'))


@router.post("/update_provider")
def update_provider(data: ProviderUpdateRequest):
    try:
        if all(
            field is None
            for field in [data.name, data.api_key, data.base_url, data.logo, data.type, data.enabled]
        ):
            return R.error(msg='请至少填写一个参数')

        updated_provider = ProviderService.update_provider(
            id=data.id,
            data=dict(data)
        )
        if updated_provider:
            return R.success(msg='更新模型供应商成功', data=updated_provider)
        return R.error(msg='更新模型供应商失败')
    except ValueError as e:
        return R.error(msg=str(e))
    except Exception as e:
        return R.error(msg=public_error(e, '更新模型供应商失败'))


@router.post('/connect_test')
def gpt_connect_test(data: TestRequest):
    # ProviderError 由全局异常处理器转成可读文案
    ModelService().connect_test(data.id, model=data.model)
    return R.success(msg='连接成功')
