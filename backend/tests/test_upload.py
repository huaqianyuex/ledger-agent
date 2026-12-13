"""头像上传回归测试。"""

from io import BytesIO

import pytest
from fastapi import UploadFile
from fastapi import HTTPException

from utils import upload


def _make_upload(filename: str, data: bytes, content_type: str = "image/jpeg") -> UploadFile:
    return UploadFile(
        filename=filename,
        file=BytesIO(data),
        headers={"content-type": content_type},
    )


@pytest.mark.asyncio
async def test_save_avatar_accepts_uppercase_extension(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "AVATAR_DIR", str(tmp_path))
    file = UploadFile(
        filename="avatar.JPG",
        file=BytesIO(b"\xff\xd8\xff\xe0" + b"0" * 32),
        headers={"content-type": "image/jpeg"},
    )

    url = await upload.save_avatar(file)

    assert url.startswith(upload.AVATAR_URL_PREFIX)
    assert url.endswith(".jpg")
    assert (tmp_path / url[len(upload.AVATAR_URL_PREFIX):]).is_file()


@pytest.mark.asyncio
async def test_save_avatar_rejects_oversize(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "AVATAR_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "MAX_AVATAR_SIZE", 100)
    # 200 字节 > 100 上限
    data = b"\xff\xd8\xff\xe0" + b"0" * 196
    file = UploadFile(filename="big.jpg", file=BytesIO(data), headers={"content-type": "image/jpeg"})

    with pytest.raises(HTTPException) as exc_info:
        await upload.save_avatar(file)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_save_avatar_rejects_bad_magic_number(tmp_path, monkeypatch):
    """文件头不是 JPEG/PNG，即使扩展名和 Content-Type 都对也应拒绝"""
    monkeypatch.setattr(upload, "AVATAR_DIR", str(tmp_path))
    # GIF magic instead of JPEG/PNG
    file = UploadFile(
        filename="fake.jpg",
        file=BytesIO(b"GIF89a" + b"0" * 32),
        headers={"content-type": "image/jpeg"},
    )

    with pytest.raises(HTTPException) as exc_info:
        await upload.save_avatar(file)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_save_avatar_rejects_unsupported_extension(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "AVATAR_DIR", str(tmp_path))
    file = UploadFile(
        filename="avatar.gif",
        file=BytesIO(b"GIF89a" + b"0" * 32),
        headers={"content-type": "image/gif"},
    )

    with pytest.raises(HTTPException) as exc_info:
        await upload.save_avatar(file)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_save_avatar_rejects_empty_file(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "AVATAR_DIR", str(tmp_path))
    file = UploadFile(
        filename="empty.jpg",
        file=BytesIO(b""),
        headers={"content-type": "image/jpeg"},
    )

    with pytest.raises(HTTPException) as exc_info:
        await upload.save_avatar(file)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_save_avatar_accepts_png(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "AVATAR_DIR", str(tmp_path))
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    file = UploadFile(
        filename="avatar.png",
        file=BytesIO(png_bytes),
        headers={"content-type": "image/png"},
    )

    url = await upload.save_avatar(file)
    assert url.endswith(".png")
    assert (tmp_path / url[len(upload.AVATAR_URL_PREFIX):]).is_file()


def test_delete_old_avatar_removes_file(tmp_path, monkeypatch):
    """旧头像在本服务目录内时，应被删除"""
    monkeypatch.setattr(upload, "AVATAR_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "AVATAR_URL_PREFIX", "/uploads/avatars/")
    target = tmp_path / "old.png"
    target.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)

    upload.delete_old_avatar("/uploads/avatars/old.png")
    assert not target.exists()


def test_delete_old_avatar_skips_external_url(tmp_path, monkeypatch):
    """不以 AVATAR_URL_PREFIX 开头的 URL（外链）不应被删除"""
    monkeypatch.setattr(upload, "AVATAR_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "AVATAR_URL_PREFIX", "/uploads/avatars/")

    # 不存在的文件，但不应抛异常
    upload.delete_old_avatar("https://cdn.example.com/avatar.png")


def test_delete_old_avatar_skips_none():
    upload.delete_old_avatar(None)


def test_delete_old_avatar_skips_path_traversal(tmp_path, monkeypatch):
    """含 ../ 的路径不应用删除"""
    monkeypatch.setattr(upload, "AVATAR_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "AVATAR_URL_PREFIX", "/uploads/avatars/")
    upload.delete_old_avatar("/uploads/avatars/../../etc/passwd")
