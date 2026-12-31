# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
Decodificador de Vídeo Unificado — PyAV H.264 / HEVC Slice Low-Delay
Autor: Dante Ferraz (MonoTech)
"""

from __future__ import annotations

import logging
import os
from typing import List, Optional
import numpy as np

from src.dav.modules.codec.base import BaseDecoder, MAGIC_H264, MAGIC_HEVC, MAGIC_RAW

logger = logging.getLogger("DAV.Codec.Decoder")

HAS_AV = False
try:
    import av
    from av.video.reformatter import VideoReformatter
    HAS_AV = True
except ImportError:
    VideoReformatter = None  # type: ignore[assignment]

HAS_CV2 = False
try:
    import cv2
    HAS_CV2 = True
except ImportError:
    pass


class VideoDecoder(BaseDecoder):
    """
    Decodificador de baixa latência com garantia estrita de buffers C-contíguos
    para compatibilidade com qualquer resolução e renderização direta em QImage.
    """

    def __init__(self):
        self._h264_dec = None
        self._hevc_dec = None
        self._decode_threads = min(8, max(4, os.cpu_count() or 4))
        self._reformatter = VideoReformatter() if (HAS_AV and VideoReformatter is not None) else None
        self.last_decode_corrupted: bool = False
        self.last_pixel_format: str = ""
        self.last_colorspace: int = 0
        self.last_color_range: int = 0

    def flush(self) -> None:
        """Limpa o DPB interno dos decodificadores H.264/HEVC antes de um IDR limpo."""
        for ctx in (self._h264_dec, self._hevc_dec):
            if ctx is not None:
                try:
                    ctx.flush_buffers()
                except Exception:
                    pass
        self.last_decode_corrupted = False

    def _get_h264_decoder(self):
        if self._h264_dec is None and HAS_AV:
            try:
                dec = av.CodecContext.create("h264", "r")
                dec.thread_type = "SLICE"
                dec.thread_count = self._decode_threads
                dec.options = {"flags": "low_delay"}
                dec.open()
                self._h264_dec = dec
                logger.info("[Codec] Decodificador H.264 Slice Low-Delay inicializado.")
            except Exception as exc:
                logger.error(f"[Codec] Falha ao abrir decodificador H.264: {exc}")
        return self._h264_dec

    def _get_hevc_decoder(self):
        if self._hevc_dec is None and HAS_AV:
            try:
                dec = av.CodecContext.create("hevc", "r")
                dec.thread_type = "SLICE"
                dec.thread_count = self._decode_threads
                dec.options = {"flags": "low_delay"}
                dec.open()
                self._hevc_dec = dec
                logger.info("[Codec] Decodificador HEVC Slice Low-Delay inicializado.")
            except Exception as exc:
                logger.error(f"[Codec] Falha ao abrir decodificador HEVC: {exc}")
        return self._hevc_dec

    def _convert_frame_to_bgr(self, frame) -> np.ndarray:
        """Converte AVFrame decodificado (4:4:4 ou 4:2:0, BT.709/BT.601) para BGR24 C-contiguo."""
        try:
            self.last_pixel_format = str(getattr(frame.format, "name", "") or "")
            self.last_colorspace = int(getattr(frame, "colorspace", 0) or 0)
            self.last_color_range = int(getattr(frame, "color_range", 0) or 0)
        except Exception:
            pass

        arr = None
        if self._reformatter is not None:
            try:
                bgr_frame = self._reformatter.reformat(frame, format="bgr24", threads=self._decode_threads)
                arr = bgr_frame.to_ndarray()
            except Exception:
                arr = None

        if arr is None:
            try:
                arr = frame.to_ndarray(format="bgr24")
            except Exception:
                if HAS_CV2:
                    try:
                        fmt = frame.format.name
                        if fmt == "yuv420p":
                            arr = cv2.cvtColor(frame.to_ndarray(), cv2.COLOR_YUV2BGR_I420)
                        elif fmt == "nv12":
                            arr = cv2.cvtColor(frame.to_ndarray(), cv2.COLOR_YUV2BGR_NV12)
                    except Exception:
                        arr = None
                if arr is None:
                    arr = frame.to_ndarray()

        # Proteção contra non-contiguous strides em resoluções como 1366x768
        if arr is not None and not arr.flags["C_CONTIGUOUS"]:
            arr = np.ascontiguousarray(arr)
        return arr

    def decode_all(self, payload: bytes, width: int = 1920, height: int = 1080) -> List[np.ndarray]:
        self.last_decode_corrupted = False
        if not payload:
            return []

        if payload.startswith(MAGIC_H264):
            dec = self._get_h264_decoder()
            if dec:
                try:
                    frames = dec.decode(av.Packet(payload[len(MAGIC_H264):]))
                    out: List[np.ndarray] = []
                    for f in frames:
                        if f is None:
                            continue
                        if getattr(f, "is_corrupt", False):
                            self.last_decode_corrupted = True
                            continue
                        out.append(self._convert_frame_to_bgr(f))
                    return out
                except Exception as exc:
                    self.last_decode_corrupted = True
                    logger.debug(f"[Codec] Erro no decode H.264: {exc}")
                    return []
            return []

        if payload.startswith(MAGIC_HEVC):
            dec = self._get_hevc_decoder()
            if dec:
                try:
                    frames = dec.decode(av.Packet(payload[len(MAGIC_HEVC):]))
                    out_hevc: List[np.ndarray] = []
                    for f in frames:
                        if f is None:
                            continue
                        if getattr(f, "is_corrupt", False):
                            self.last_decode_corrupted = True
                            continue
                        out_hevc.append(self._convert_frame_to_bgr(f))
                    return out_hevc
                except Exception as exc:
                    self.last_decode_corrupted = True
                    logger.debug(f"[Codec] Erro no decode HEVC: {exc}")
                    return []
            return []

        if payload.startswith(MAGIC_RAW):
            raw = payload[len(MAGIC_RAW):]
            if len(raw) == width * height * 4:
                arr = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 4))[:, :, :3]
                if not arr.flags["C_CONTIGUOUS"]:
                    arr = np.ascontiguousarray(arr)
                return [arr]
            return []

        if payload.startswith(b"\xff\xd8") and HAS_CV2:
            arr = np.frombuffer(payload, dtype=np.uint8)
            res = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            return [res] if res is not None else []

        if len(payload) == width * height * 4:
            arr = np.frombuffer(payload, dtype=np.uint8).reshape((height, width, 4))[:, :, :3]
            if not arr.flags["C_CONTIGUOUS"]:
                arr = np.ascontiguousarray(arr)
            return [arr]

        return []

    def decode(self, payload: bytes, width: int = 1920, height: int = 1080) -> Optional[np.ndarray]:
        frames = self.decode_all(payload, width, height)
        return frames[-1] if frames else None

    def close(self) -> None:
        self._h264_dec = None
        self._hevc_dec = None


HybridDecoder = VideoDecoder

