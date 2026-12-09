"""入库转码测试：默认关闭、RLE 压缩、解压回原生语法以及环境变量开关。"""

from pathlib import Path

import numpy as np
import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.pixels import get_encoder
from pydicom.uid import (
    ExplicitVRLittleEndian,
    JPEG2000Lossless,
    RLELossless,
)
from pynetdicom.sop_class import CTImageStorage

from dicomhub.config import Settings
from dicomhub.dicomio import read_dataset
from dicomhub.storage import InstanceStore
from dicomhub.transcode import ensure_available, target_uid

STUDY_UID = "1.2.826.0.1.3680043.10.3000.1"
SERIES_UID = "1.2.826.0.1.3680043.10.3000.1.1"
SOP_UID = "1.2.826.0.1.3680043.10.3000.1.1.1"


def _pixels() -> np.ndarray:
    """4x4 的 16 位灰度图，取值各不相同便于校验无损。"""
    return np.arange(16, dtype=np.uint16).reshape(4, 4)


def _sample(with_pixels: bool = True) -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = SOP_UID
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = SOP_UID
    ds.PatientID = "P001"
    ds.PatientName = "Zhang^San"
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.Modality = "CT"

    if with_pixels:
        ds.Rows = 4
        ds.Columns = 4
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 0
        ds.PixelData = _pixels().tobytes()
    return ds


def _store(tmp_path: Path, target: str | None) -> InstanceStore:
    settings = Settings(data_dir=tmp_path)
    store = InstanceStore(
        settings.storage_dir,
        settings.db_path,
        deid_name=None,  # 本组测试只关心转码，关闭脱敏避免干扰
        transcode_target=target,
    )
    store.init_db()
    return store


def test_target_uid_parsing() -> None:
    # 关闭取值统一返回 None。
    assert target_uid(None) is None
    assert target_uid("") is None
    assert target_uid("OFF") is None
    # 大小写不敏感。
    assert target_uid("RLE") == RLELossless
    # 未知取值直接报错，避免配置拼写错误被静默忽略。
    with pytest.raises(ValueError):
        target_uid("bogus")


def test_default_off_keeps_syntax(tmp_path: Path) -> None:
    store = _store(tmp_path, None)
    path = store.save(_sample())

    stored = read_dataset(path)
    assert stored.file_meta.TransferSyntaxUID == ExplicitVRLittleEndian
    assert np.array_equal(stored.pixel_array, _pixels())


def test_rle_transcode_is_lossless(tmp_path: Path) -> None:
    store = _store(tmp_path, "rle")
    path = store.save(_sample())

    stored = read_dataset(path)
    assert stored.file_meta.TransferSyntaxUID == RLELossless
    # 转码只改传输语法，SOPInstanceUID 必须保持不变。
    assert stored.SOPInstanceUID == SOP_UID
    assert np.array_equal(stored.pixel_array, _pixels())


def test_decompress_to_explicit_vr_le(tmp_path: Path) -> None:
    # 先手工压成 RLE，模拟库里已有的压缩实例，再验证能解压回原生语法。
    source = _sample()
    # 压缩时保留原 UID，模拟库里已有且 UID 未变的压缩实例。
    source.compress(RLELossless, generate_instance_uid=False)
    assert source.file_meta.TransferSyntaxUID == RLELossless

    store = _store(tmp_path, "explicit-vr-le")
    path = store.save(source)

    stored = read_dataset(path)
    assert stored.file_meta.TransferSyntaxUID == ExplicitVRLittleEndian
    # pydicom 的 decompress 默认会重建 SOPInstanceUID，这里必须保留原值。
    assert stored.SOPInstanceUID == SOP_UID
    assert np.array_equal(stored.pixel_array, _pixels())


def test_non_pixel_instance_is_skipped(tmp_path: Path) -> None:
    store = _store(tmp_path, "rle")
    path = store.save(_sample(with_pixels=False))

    stored = read_dataset(path)
    # 没有像素数据时保持原传输语法。
    assert stored.file_meta.TransferSyntaxUID == ExplicitVRLittleEndian


def test_unknown_target_rejected_at_startup(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    with pytest.raises(ValueError):
        InstanceStore(
            settings.storage_dir,
            settings.db_path,
            transcode_target="bogus",
        )


def test_missing_encoder_rejected_at_startup(tmp_path: Path) -> None:
    # 本机未安装 JPEG 2000 编码插件；若环境装了就跳过此断言。
    if get_encoder(JPEG2000Lossless).is_available:
        pytest.skip("JPEG 2000 encoder is installed in this environment")
    settings = Settings(data_dir=tmp_path)
    with pytest.raises(RuntimeError):
        InstanceStore(
            settings.storage_dir,
            settings.db_path,
            transcode_target="jpeg2000",
        )


def test_transcode_env_switch(monkeypatch) -> None:
    # 未配置时默认不转码。
    monkeypatch.delenv("DICOMHUB_TRANSCODE", raising=False)
    assert Settings.from_env().transcode_target is None

    monkeypatch.setenv("DICOMHUB_TRANSCODE", "rle")
    enabled = Settings.from_env()
    assert enabled.transcode_target == "rle"
    ensure_available(enabled.transcode_target)  # RLE 编码器内置，必须可用
