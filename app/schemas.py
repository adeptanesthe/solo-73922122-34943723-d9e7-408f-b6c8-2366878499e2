"""HTTP 请求体模型。

地址采用宽松但结构化的校验：接受 EVM 风格 ``0x`` + 十六进制，也接受
``alice``、``holder-1`` 这类离线演示地址；service 层会统一 trim + 小写归一。
装备号限定为字母数字与 ``_.:-``，避免路径/注入歧义。
"""
from __future__ import annotations

from pydantic import BaseModel, Field

_EQ_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$"
_ADDR_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"


class SynthesizeIn(BaseModel):
    eq_id: str = Field(..., min_length=1, max_length=64, pattern=_EQ_ID_PATTERN,
                       description="装备号，全局唯一")
    name: str = Field(..., min_length=1, max_length=128, description="装备名称")
    initial_holder: str = Field(..., min_length=1, max_length=128, pattern=_ADDR_PATTERN,
                                description="期初持有人地址")
    operator: str = Field(..., min_length=1, max_length=128, pattern=_ADDR_PATTERN,
                          description="操作地址；合成时必须与期初持有人一致")


class AttachIn(BaseModel):
    child_eq_id: str = Field(..., pattern=_EQ_ID_PATTERN,
                             description="要装入的最外层装备（子件根）")
    parent_eq_id: str = Field(..., pattern=_EQ_ID_PATTERN,
                              description="接收它的容器装备")
    operator: str = Field(..., pattern=_ADDR_PATTERN, description="操作地址")


class DetachIn(BaseModel):
    eq_id: str = Field(..., pattern=_EQ_ID_PATTERN,
                        description="要拆出的装备；它及其下属装备一起成为新的最外层整包")
    operator: str = Field(..., pattern=_ADDR_PATTERN, description="操作地址")


class TransferIn(BaseModel):
    root_eq_id: str = Field(..., pattern=_EQ_ID_PATTERN,
                             description="要整包过户的最外层装备号")
    operator: str = Field(..., pattern=_ADDR_PATTERN, description="过户操作地址，须为入账时点持有人")
    to_address: str = Field(..., min_length=1, max_length=128, pattern=_ADDR_PATTERN,
                            description="受让方地址")


class PledgeIn(BaseModel):
    eq_id: str = Field(..., pattern=_EQ_ID_PATTERN,
                       description="作担保的装备号；该装备可位于整包内任意层级")
    operator: str = Field(..., pattern=_ADDR_PATTERN,
                          description="操作地址；必须是登记时点的持有人")
    pledgee: str = Field(..., min_length=1, max_length=128, pattern=_ADDR_PATTERN,
                         description="质权人地址；只有该地址能凭质押单号解押")


class ReleaseIn(BaseModel):
    pledge_no: str = Field(..., min_length=1, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,31}$",
                           description="质押单号，如 PL-00000012")
    operator: str = Field(..., pattern=_ADDR_PATTERN,
                          description="操作地址；必须是该质权人在单上登记的地址")
