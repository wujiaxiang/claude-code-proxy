"""Dashboard Pydantic 请求体模型（从 routes.py 抽出，逻辑不变）。"""

from typing import Dict, List, Optional

from pydantic import BaseModel, Field


class ModelsUpdate(BaseModel):
    models: Optional[List] = None
    modelDefaults: Optional[Dict] = None



class AggregateConfigUpdate(BaseModel):
    name: Optional[str] = None
    virtualModels: Optional[Dict[str, dict]] = None
    poolDefaults: Optional[Dict[str, object]] = None
    quotaErrorPatterns: Optional[List[str]] = None



class TargetUpdate(BaseModel):
    label: Optional[str] = None
    listenPort: Optional[int] = None
    category: Optional[str] = None
    handler: Optional[str] = None
    isFree: Optional[bool] = None
    enabled: Optional[bool] = None
    targetHost: Optional[str] = None
    targetPort: Optional[int] = None
    targetProtocol: Optional[str] = None
    routePrefix: Optional[str] = None
    models: Optional[List] = None
    replaceModels: Optional[bool] = None
    crackTool: Optional[str] = None
    secretRef: Optional[str] = None
    apikeyEnv: Optional[str] = None



class SecretUpdate(BaseModel):
    value: str = ""



class SecretBulkUpdate(BaseModel):
    """批量导入私密数据（破解网关多字段：token/refreshToken/userId 等）。"""
    data: Dict[str, str] = Field(default_factory=dict)




class CodebuddyAcpTier(BaseModel):
    """CodeBuddy ACP 单档位：默认免费模型 + 收费降级模型。"""
    default_model: str = ""
    fallback_model: str = ""


class CodebuddyAcpConfigUpdate(BaseModel):
    """CodeBuddy ACP 模型档位配置（两档：pro=能力/大任务，flash=速度/简单任务）+ 执行 agent。"""
    pro: CodebuddyAcpTier
    flash: CodebuddyAcpTier
    agent: Optional["CodebuddyAcpAgent"] = None


class CodebuddyAcpAgent(BaseModel):
    """CodeBuddy ACP 外包执行 agent（--agents 内联定义 + --agent 指定为主 agent）。"""
    name: str = "outsourcer"
    enabled: bool = True
    prompt: str = ""


# CodebuddyAcpConfigUpdate 扩展 agent 段（Optional 保持向后兼容）
