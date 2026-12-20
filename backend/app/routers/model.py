from fastapi import APIRouter, Path
from pydantic import BaseModel, Field

from app.services.model import ModelService
from app.utils.response import ResponseWrapper as R
from app.utils.security import public_error

router = APIRouter()
modelService = ModelService()


class CreateModelRequest(BaseModel):
    provider_id: str = Field(max_length=200)
    model_name: str = Field(max_length=200)


# 返回体：模型信息
class ModelItem(BaseModel):
    id: int
    model_name: str


@router.get("/model_list")
def model_list():
    try:
        return R.success(modelService.get_all_models(True), msg="获取模型列表成功")
    except Exception as e:
        return R.error(public_error(e, "获取模型列表失败"))


@router.delete("/models/{model_id}")
def delete_model(model_id: int = Path(..., ge=1)):
    """删除模型。

    历史实现是 GET /models/delete/{model_id}：删除属于副作用操作，走 GET 会被
    浏览器预取、爬虫、<img src> 之类的东西意外触发。改为 DELETE。
    """
    try:
        success = modelService.delete_model_by_id(model_id)
        if success:
            return R.success(msg="模型删除成功")
        return R.error("模型不存在或删除失败")
    except Exception as e:
        return R.error(f"删除模型失败: {public_error(e)}")


@router.get("/model_list/{provider_id}")
def model_list_by_provider(provider_id: str = Path(..., max_length=200)):
    return R.success(modelService.get_all_models_by_id(provider_id))


@router.post("/models")
def create_model(data: CreateModelRequest):
    success = ModelService.add_new_model(data.provider_id, data.model_name)
    if not success:
        return R.error("模型添加失败")
    return R.success(msg="模型添加成功")


@router.get("/model_enable/{provider_id}")
def get_enabled_models_by_provider(provider_id: str = Path(..., max_length=200)):
    try:
        models = modelService.get_enabled_models_by_provider(provider_id)
        return R.success(models, msg="获取启用模型成功")
    except Exception as e:
        return R.error(f"获取启用模型失败: {public_error(e)}")
