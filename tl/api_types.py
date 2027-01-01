"""共享类型。

供 `tl/tl_api.py` 与各供应商实现共用的请求配置/异常类型。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ApiRequestConfig:
    """API 请求配置（基于 Gemini 官方文档）"""

    model: str
    prompt: str
    api_type: str = "openai"
    api_base: str | None = None
    api_key: str | None = None
    candidate_id: str | None = None
    resolution: str | None = None
    aspect_ratio: str | None = None
    enable_grounding: bool = False
    response_modalities: str = "TEXT_IMAGE"  # 默认同时返回文本和图像
    max_tokens: int = 1000
    reference_images: list[str] | None = None
    response_text: str | None = None  # 存储文本响应
    enable_smart_retry: bool = True  # 智能重试开关
    enable_text_response: bool = False  # 文本响应开关
    force_resolution: bool = False  # 强制传递分辨率参数
    suppress_resolution: bool = False  # 显式不发送分辨率/比例参数
    image_input_mode: str = "force_base64"  # 参考图统一转 base64
    provider_settings: dict | None = None  # 当前候选供应商的请求级配置
    generation_settings: dict | None = None  # 已校验的 Studio 单次生成参数覆盖
    proxy: str | None = None  # 当前请求使用的代理
    requested_provider: str | None = None  # 显式供应商选择
    requested_model: str | None = None  # 显式原始模型或别名选择
    requested_candidate_id: str | None = None
    route_all_candidates: bool = False  # 工作台请求：路由范围含未入轮询的启用候选
    negative_prompt: str | None = None  # 请求级负面提示词覆盖
    watermark: bool | None = None  # 请求级水印覆盖
    quality: str | None = None  # 请求级质量覆盖
    output_format: str | None = None  # 请求级输出格式覆盖
    image_count: int = 1  # 本次上游请求期望返回的图片数量
    effective_image_count: int = 1  # 当前候选实际单次请求数量
    model_alias: str | None = None  # 当前候选展示别名
    http_download_source_urls: dict[str, str] = field(
        default_factory=dict, repr=False, compare=False
    )  # 本次调用落盘来源映射
    skip_source_urls: set[str] = field(default_factory=set, repr=False, compare=False)

    # 官方文档推荐参数
    temperature: float = 0.7  # 控制生成随机性，0.0-1.0
    seed: int | None = None  # 固定种子以确保一致性
    safety_settings: dict | None = None  # 安全设置

    # 自定义 API 参数名（支持不同 API 的字段命名差异）
    resolution_param_name: str = ""  # 分辨率参数名，留空由 provider 协议默认
    aspect_ratio_param_name: str = ""  # 长宽比参数名，留空由 provider 协议默认
    retry_count: int = 0  # 本次请求成功前发生的重试次数
    token_usage: dict[str, int] | None = None  # 本次请求返回的 token 用量
    retry_note: str | None = None  # 可展示给用户的重试说明
    successful_candidate_id: str | None = None
    successful_provider: str | None = None
    successful_model: str | None = None
    successful_model_alias: str | None = None
    routing_mode: str = "full_polling"
    request_deadline: float | None = None  # 单调时钟；仅在一次请求生命周期内有效
    request_source: str | None = None  # 任务来源（command/llm_tool/llm_batch 等）

    def __post_init__(self) -> None:
        if self.seed is None:
            return
        # 部分 provider 从候选 settings 取 seed，请求级值需覆盖候选默认值。
        settings = dict(self.provider_settings or {})
        settings["seed"] = self.seed
        self.provider_settings = settings


class APIError(Exception):
    """API 错误基类"""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        error_type: str | None = None,
        error_code: str | None = None,
        retryable: bool | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        self.error_code = (
            error_code  # 具体错误码，如 "RateLimitExceeded.EndpointRPMExceeded"
        )
        # 三态重试标志：None=使用通用逻辑判断，True/False=供应商显式指定
        self.retryable = retryable
        self.retry_after = retry_after
