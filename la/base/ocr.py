"""PDF / 图片 → 文字:DeepSeek 官方 OCR(2026-12-01,D191)。

⭐ 为什么走远端而不是本地模型(对比见 docs/决策记录.md D191):
   本地那条路是 DeepSeek-OCR(3B,开源,MIT/Apache):要 6GB 权重 + torch + 8G 显存,
   而这台机器是 RTX 4060 Laptop 8G —— 能跑,但只能跑,不能常年挂着;环境还是 Python 3.14,
   没人验证过 torch/transformers 在那上面不出怪事。
   远端按页计费 1.5 元/1000 页(0.0015 元/页),零新依赖(httpx 本来就有)。

⚠️ 代价必须写进结果里:文件会**上传到 api.deepseek.com**。用户 2026-12-01 明确拍板
   "不要开关,没字或是图片就调 OCR" —— 所以这里没有开关,只有 extract.py 在结果里
   如实写一行"文件已上传"。

只用 text_recognition:我们要的是**文字**,不是版面。
rich_layout_recognition 会把图按位置裁出来、还带 <|ref|><|box|> 坐标标记,
那是"给模型看版面"的用法;抽取层只负责把字拿出来。

接口形状(POST /v1/tools/ocr,multipart):
  * 两个必填字段 file / purpose,**purpose 必须在 file 之前**(httpx 先编码 data 再编码 files);
  * 成功:JSON {page_count, pages:[{index,text,finish_reason}], usage};
  * 失败:非 200,或 200 但 body 里是 {"error": {...}}(识别开始后才失败的那类);
  * 识别期间服务端持续发换行保活,JSON 前面可能有空行 —— 直接按 JSON 解析即可。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from .. import config

#: 官方端点(与对话同一个 key,Bearer 鉴权)
OCR_PATH = "/v1/tools/ocr"
#: 两种解析方式。抽取层默认只认文字。
PURPOSE_TEXT = "text_recognition"
PURPOSE_RICH_LAYOUT = "rich_layout_recognition"

#: 计费:1.5 元 / 1000 页(官方定价页"文件解析与 OCR 价格")。单价只有一处(config)。
FEE_PER_PAGE = config.EXTRACT_OCR_FEE_PER_PAGE

#: 单次上传的字节上限(官方 100 MiB)
MAX_BYTES = 100 * 1024 * 1024


class OcrError(RuntimeError):
    """OCR 失败的统一出口。消息是给模型/用户看的**人话**。"""


@dataclass(frozen=True)
class OcrPage:
    index: int
    text: str
    #: True = 这一页撞到输出上限(finish_reason=length),文本不完整。
    truncated: bool = False


@dataclass(frozen=True)
class OcrResult:
    pages: tuple[OcrPage, ...] = ()
    purpose: str = PURPOSE_TEXT
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def page_count(self) -> int:
        return len(self.pages)

    @property
    def fee(self) -> float:
        """这次大约花了多少钱(元)。结果里如实报,别让用户猜。"""
        return round(self.page_count * FEE_PER_PAGE, 4)

    @property
    def text(self) -> str:
        """逐页拼成模型能读的样子。页首加 "## 第 N 页",与 pypdf 那条路同一形状。"""
        parts: list[str] = []
        for page in self.pages:
            body = str(page.text or "").strip()
            if body:
                parts.append("## 第 " + str(page.index + 1) + " 页\n" + body)
        return "\n\n".join(parts)

    @property
    def hit_pages(self) -> int:
        return sum(1 for page in self.pages if str(page.text or "").strip())

    @property
    def truncated_pages(self) -> list[int]:
        return [page.index + 1 for page in self.pages if page.truncated]


def _error_detail(status: int, data: dict[str, Any], text: str) -> str:
    """把接口错误翻成**能照做**的一句话(照 web.py 的同一条口径)。"""
    error = data.get("error") if isinstance(data.get("error"), dict) else {}
    message = str(error.get("message") or "").strip()
    lowered = message.lower()
    # 先认几条"重试也没用"的(官方文档列出来的),再说 HTTP 状态码。
    if "password" in lowered:
        return "这个文件有打开密码,先去掉密码再试"
    if "more than 1000 pages" in lowered:
        return "超过 1000 页,拆开再试"
    if "could not be parsed" in lowered or "format is not supported" in lowered:
        return "这份文件解析不了(格式不支持,或者文件本身坏了)"
    if "image could not be decoded" in lowered:
        return "图片解不开(可能已经损坏)"
    if "did not finish" in lowered or "did not finish within" in lowered:
        return "识别超时了(官方上限 180 秒),这份文件太大,拆开再试"
    if status <= 0:
        # 识别已经开始(HTTP 200)之后才失败的那种:body 里只有一个 error
        return message or "识别没有完成(对方只回了错误,没给原因)"
    if status == 400:
        return "请求不合法,或者这个文件处理不了(400)"
    if status == 401:
        return "API key 无效或过期(401)"
    if status == 402:
        return "余额不足,先充值(402)"
    if status == 408:
        return "上传太慢(408),网络好的时候再试"
    if status == 413:
        return "文件太大(413,上限 100 MiB)"
    if status == 429:
        return "同时识别的东西太多(429),稍等再试"
    if status >= 500:
        return "OCR 服务端出错(" + str(status) + "),稍等再试"
    return (message or ("HTTP " + str(status) + " " + text[:120])).strip()


def post_multipart(
    url: str,
    *,
    headers: dict[str, str],
    data: dict[str, str],
    files: dict[str, tuple[str, bytes, str]],
    timeout_s: float,
) -> tuple[int, dict[str, Any], str]:
    """POST 一个 multipart,返回 (状态码, JSON, 原始文本)。

    ⚠️ 单独抽出来是为了**能被测试注入** —— 官方接口的解析与错误映射必须可测,
       而且测试不该打真网(那是真花钱)。
    """
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout_s)) as client:
            response = client.post(url, headers=headers, data=data, files=files)
    except httpx.HTTPError as exc:
        raise OcrError("OCR 请求失败:" + type(exc).__name__ + " " + str(exc)[:120]) from exc
    text = str(response.text or "")
    try:
        payload = json.loads(text) if text.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return int(response.status_code), payload, text


class DeepSeekOCR:
    """官方 OCR。一个 key、一个端点,形状见模块顶部。"""

    name = "deepseek"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        timeout_s: float | None = None,
        poster: Any = None,
    ) -> None:
        self.api_key = str(api_key or "")
        self.base_url = str(base_url or config.DEFAULT_BASE_URL).rstrip("/")
        self.timeout_s = float(timeout_s or config.EXTRACT_OCR_TIMEOUT_S)
        self._poster = poster or post_multipart

    def recognize(
        self,
        data: bytes,
        *,
        filename: str = "",
        purpose: str = PURPOSE_TEXT,
    ) -> OcrResult:
        """一份文件 → 逐页文字。失败抛 OcrError(消息能照做)。"""
        if not self.api_key:
            raise OcrError("没有 DeepSeek API key,OCR 用不了")
        blob = bytes(data or b"")
        if not blob:
            raise OcrError("文件是空的")
        limit = min(MAX_BYTES, int(config.EXTRACT_OCR_MAX_BYTES or MAX_BYTES))
        if len(blob) > limit:
            raise OcrError(
                "文件太大(" + str(round(len(blob) / 1048576, 1)) + " MiB,OCR 上限 "
                + str(round(limit / 1048576, 1)) + " MiB);拆开或压缩后再试"
            )
        name = str(filename or "scan.pdf")
        headers = {"Authorization": "Bearer " + self.api_key}
        status, payload, text = self._poster(
            self.base_url + OCR_PATH,
            headers=headers,
            data={"purpose": purpose},
            files={"file": (name, blob, _media_type(blob, name))},
            timeout_s=self.timeout_s,
        )
        if status != 200:
            raise OcrError("OCR 接口返回 " + str(status) + ":" + _error_detail(status, payload, text))
        if isinstance(payload.get("error"), dict):
            raise OcrError("OCR 没识别成:" + _error_detail(0, payload, text))
        return _parse_result(payload, purpose=purpose)


def _media_type(data: bytes, name: str) -> str:
    """给上传用的 MIME。认不出就交给对方按内容判断(官方本来就是"按实际内容判格式")。"""
    from .sniff import sniff_media_type

    media = sniff_media_type(data)
    if media == "application/octet-stream" and name.lower().endswith(".pdf"):
        return "application/pdf"
    return media


def _parse_result(payload: dict[str, Any], *, purpose: str) -> OcrResult:
    """响应 → OcrResult。认不出的条目**跳过**,不猜。"""
    pages: list[OcrPage] = []
    raw_pages = payload.get("pages")
    for position, item in enumerate(raw_pages if isinstance(raw_pages, list) else []):
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index", position))
        except (TypeError, ValueError):
            index = position
        pages.append(OcrPage(
            index=index,
            text=str(item.get("text") or ""),
            truncated=str(item.get("finish_reason") or "") == "length",
        ))
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    return OcrResult(pages=tuple(pages), purpose=purpose, usage=dict(usage))


def build_ocr(settings: Any) -> DeepSeekOCR | None:
    """按设置装配。**缺 key / 离线模式就返回 None**,由调用方如实降级——不假装能用。

    ⚠️ provider=fake 是测试与离线模式(与视觉模型那条路同一个口径:没配就不调)。
    """
    if settings is None:
        return None
    if str(getattr(settings, "provider", "") or "").strip().lower() == "fake":
        return None
    key = str(getattr(settings, "api_key", "") or "").strip()
    if not key:
        return None
    return DeepSeekOCR(api_key=key, base_url=str(getattr(settings, "base_url", "") or ""))


__all__ = [
    "OCR_PATH", "PURPOSE_TEXT", "PURPOSE_RICH_LAYOUT", "FEE_PER_PAGE", "MAX_BYTES",
    "OcrError", "OcrPage", "OcrResult", "DeepSeekOCR", "build_ocr", "post_multipart",
]
