"""自带 key（BYOK）：用户填自己的 OpenAI API key，AI 调用走他自己的账户，不扣平台额度。

安全设计（改这里之前先读完）：
- key 只以密文入库：Cloud KMS 专用密钥 `byok` 直接加密，附加认证数据（AAD）= 账户邮箱——
  密文换到别人的行上解不开，数据库被整表拷走也只是一堆密文。
- 权限拆开：网关（公网入口）只有「加密」权限，**解不开任何 key**；只有计量服务（不对公网、
  只接引擎与任务服务的调用）有「解密」权限，解出来只放在内存里（同一份密文记 5 分钟）。
- 明文 key 不落日志、不回给浏览器（页面只显示末 4 位）、不进引擎、不进导出。
- 保存前先拿它问一次 OpenAI（列出要用的模型）：填错的、过期的当场拒，不让夜扫才发现。
- 用户的 key 出错（失效 / 没钱）只告诉用户本人，不告警运营者、也不悄悄改扣平台额度。

没配 KMS 密钥（BYOK_KMS_KEY）时整个功能不出现——不存在「先用明文凑合」的模式。
"""

from __future__ import annotations

import base64
import re
import time

import httpx

METADATA_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
OPENAI_MODELS = "https://api.openai.com/v1/models/"
# OpenAI 的 key：sk-…（旧）/ sk-proj-…（项目）/ sk-svcacct-…（服务账号）；只收这个字符集，挡住夹带
KEY_RE = re.compile(r"sk-[A-Za-z0-9_\-]{20,300}")
CACHE_S = 300


class ByokError(RuntimeError):
    """填的 key 不能用：code 给页面挑文案（invalid / model / format / upstream）。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


def last4(key: str) -> str:
    return key[-4:]


class KmsCipher:
    """Cloud KMS 直接加解密（key 不到 1 KB，不必信封加密）。凭据取自 Cloud Run 的服务账号。"""

    def __init__(self, key_name: str, http: httpx.AsyncClient | None = None):
        self.key_name = key_name
        self.http = http or httpx.AsyncClient(timeout=10)
        self._token: tuple[str, float] = ("", 0.0)

    async def _auth(self) -> dict:
        tok, exp = self._token
        if not tok or exp < time.time() + 60:
            r = await self.http.get(METADATA_TOKEN, headers={"Metadata-Flavor": "Google"})
            r.raise_for_status()
            d = r.json()
            tok = d["access_token"]
            self._token = (tok, time.time() + int(d.get("expires_in", 300)))
        return {"Authorization": f"Bearer {tok}"}

    async def _call(self, op: str, body: dict) -> dict:
        r = await self.http.post(f"https://cloudkms.googleapis.com/v1/{self.key_name}:{op}",
                                 json=body, headers=await self._auth())
        if r.status_code >= 400:          # 正文是 KMS 的错误说明，不含明文
            raise RuntimeError(f"kms {op} {r.status_code}")
        return r.json()

    async def encrypt(self, plaintext: str, aad: str) -> str:
        out = await self._call("encrypt", {"plaintext": _b64(plaintext.encode()),
                                           "additionalAuthenticatedData": _b64(aad.encode())})
        return out["ciphertext"]

    async def decrypt(self, ciphertext: str, aad: str) -> str:
        out = await self._call("decrypt", {"ciphertext": ciphertext,
                                           "additionalAuthenticatedData": _b64(aad.encode())})
        return base64.b64decode(out["plaintext"]).decode()


class FakeCipher:
    """测试用：可逆但绑定 AAD（换了账户解不开），与 KMS 的行为一致。"""

    async def encrypt(self, plaintext: str, aad: str) -> str:
        return _b64(f"{aad}\0{plaintext}".encode()[::-1])

    async def decrypt(self, ciphertext: str, aad: str) -> str:
        a, _, p = base64.b64decode(ciphertext)[::-1].decode().partition("\0")
        if a != aad:
            raise RuntimeError("aad mismatch")
        return p


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


async def validate(http: httpx.AsyncClient, key: str, models: list[str]) -> None:
    """拿 key 逐个问 OpenAI「这个模型我能不能用」（不花钱）。不行就抛 ByokError。

    受限 key（restricted）可能没开「Models: read」→ 403：算通过——真正调用时才见分晓，出错照样会告诉用户。
    """
    if not KEY_RE.fullmatch(key):
        raise ByokError("format")
    for m in models:
        try:
            r = await http.get(OPENAI_MODELS + m, headers={"Authorization": f"Bearer {key}"})
        except httpx.HTTPError as e:
            raise ByokError("upstream") from e
        if r.status_code == 401:
            raise ByokError("invalid")
        if r.status_code == 404:
            raise ByokError("model", m)
        if r.status_code == 403:
            continue
        if r.status_code >= 400:
            raise ByokError("upstream", str(r.status_code))


class KeyRing:
    """计量服务用：按账户取出解密后的 key。每次都回库看当前那一行（用户改了 / 删了立刻生效），
    同一份密文解过一次就在内存里记 5 分钟，不必每次调 KMS。"""

    def __init__(self, store, cipher):
        self.store = store
        self.cipher = cipher
        self._plain: dict[str, tuple[str, str, float]] = {}     # email → (密文, 明文, 到期)

    async def key_for(self, email: str) -> tuple[str | None, str | None]:
        """(状态, 明文 key)。没填过 → (None, None)；失效 / 没钱 → (状态, None)——调用方照样拒，
        不改用平台额度（他删掉 key 才算改回用额度）。"""
        e = email.lower()
        row = self.store.byok_get(e)
        if not row or row["status"] != "active":
            self._plain.pop(e, None)
            return (row["status"] if row else None), None
        hit = self._plain.get(e)
        if hit and hit[0] == row["ciphertext"] and hit[2] > time.time():
            return "active", hit[1]
        key = await self.cipher.decrypt(row["ciphertext"], e)
        self._plain[e] = (row["ciphertext"], key, time.time() + CACHE_S)
        return "active", key
