# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
DA-V Glass Design System - Icones vetoriais
Autor: Dante Ferraz (MonoTech)

Icones desenhados com QPainterPath (sem arquivos de imagem e sem emoji), escalaveis e
nitidos em qualquer DPI. Cada funcao desenha dentro de um QRectF quadrado e aplica
sombreamento projetado suave para legibilidade sobre vidro ou video ao vivo.
"""

from __future__ import annotations

import math
from typing import Callable, Optional

from src.ui.glass import tokens as T
from src.ui.qt_compat import QColor, QPainter, QPainterPath, QPen, QPointF, QRectF, Qt


def _white(alpha: float = 1.0) -> QColor:
    c = QColor(255, 255, 255)
    c.setAlphaF(max(0.0, min(1.0, alpha)))
    return c


def _shadow_color(alpha: float, weight: float) -> QColor:
    r, g, b, base_a = T.ICON_SHADOW_RGBA
    c = QColor(r, g, b)
    c.setAlphaF(max(0.0, min(1.0, (base_a / 255.0) * alpha * weight)))
    return c


def _render_shadowed(
    p: QPainter,
    box: QRectF,
    alpha: float,
    draw_geom: Callable[[QPainter, QRectF, QColor], None],
    *,
    shadow: bool = True,
    color: Optional[QColor] = None,
) -> None:
    """Renderiza geometria vetorial com duas camadas suaves de sombra antes do traço principal."""
    if alpha <= 0.005:
        return
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if shadow:
        dy = max(1.0, min(box.width(), box.height()) * 0.045)
        c = box.center()
        halo_box = QRectF(
            c.x() - box.width() * 0.52,
            c.y() - box.height() * 0.52,
            box.width() * 1.04,
            box.height() * 1.04,
        )
        p.save()
        p.translate(0.0, dy * 1.15)
        draw_geom(p, halo_box, _shadow_color(alpha, 0.42))
        p.restore()

        p.save()
        p.translate(0.0, dy * 0.85)
        draw_geom(p, box, _shadow_color(alpha, 0.72))
        p.restore()

    if color is not None:
        fg = QColor(color)
        fg.setAlphaF(max(0.0, min(1.0, fg.alphaF() * alpha)))
    else:
        fg = _white(alpha)
    draw_geom(p, box, fg)
    p.restore()


def _draw_menu_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    bar_h = box.height() * 0.15
    gap = box.height() * 0.17
    total = bar_h * 3 + gap * 2
    y = box.center().y() - total / 2.0
    w = box.width() * 0.86
    x = box.center().x() - w / 2.0
    for _ in range(3):
        p.drawRoundedRect(QRectF(x, y, w, bar_h), bar_h / 2, bar_h / 2)
        y += bar_h + gap


def draw_menu(p: QPainter, box: QRectF, alpha: float = 1.0, shadow: bool = True) -> None:
    """Tres barras horizontais (hamburger)."""
    _render_shadowed(p, box, alpha, _draw_menu_geom, shadow=shadow)


def _gear_path(c: QPointF, r: float, teeth: int = 8) -> QPainterPath:
    """Engrenagem: contorno com dentes trapezoidais e furo central."""
    outer, root = r, r * 0.74
    pts = []
    step = 2 * math.pi / teeth
    half_tooth = step * 0.22
    half_base = step * 0.31
    for k in range(teeth):
        a = k * step - math.pi / 2
        for ang, rad in (
            (a - half_base, root),
            (a - half_tooth, outer),
            (a + half_tooth, outer),
            (a + half_base, root),
        ):
            pts.append(QPointF(c.x() + rad * math.cos(ang), c.y() + rad * math.sin(ang)))
    path = QPainterPath()
    path.moveTo(pts[0])
    for pt in pts[1:]:
        path.lineTo(pt)
    path.closeSubpath()
    hole = QPainterPath()
    hole.addEllipse(c, r * 0.34, r * 0.34)
    return path.subtracted(hole)


def _draw_gear_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawPath(_gear_path(box.center(), min(box.width(), box.height()) / 2.0))


def draw_gear(p: QPainter, box: QRectF, alpha: float = 1.0, shadow: bool = True) -> None:
    """Engrenagem (configuracoes)."""
    _render_shadowed(p, box, alpha, _draw_gear_geom, shadow=shadow)


def _arrow_head(p: QPainter, center: QPointF, radius: float, angle_deg: float, size: float) -> None:
    """Ponta de seta no fim de um arco percorrido no sentido anti-horario."""
    a = math.radians(angle_deg)
    tip_base = QPointF(center.x() + radius * math.cos(a), center.y() - radius * math.sin(a))
    tangent = QPointF(-math.sin(a), -math.cos(a))
    radial = QPointF(math.cos(a), -math.sin(a))
    tip = QPointF(tip_base.x() + tangent.x() * size * 1.1, tip_base.y() + tangent.y() * size * 1.1)
    b1 = QPointF(tip_base.x() + radial.x() * size, tip_base.y() + radial.y() * size)
    b2 = QPointF(tip_base.x() - radial.x() * size, tip_base.y() - radial.y() * size)
    head = QPainterPath()
    head.moveTo(tip)
    head.lineTo(b1)
    head.lineTo(b2)
    head.closeSubpath()
    p.drawPath(head)


def _draw_refresh_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    c = box.center()
    r = size * 0.36
    stroke = size * 0.15
    arc_rect = QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)

    pen = QPen(color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.FlatCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    sweep = 128
    for start in (28, 208):
        p.drawArc(arc_rect, int(start * 16), int(sweep * 16))

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    for start in (28, 208):
        _arrow_head(p, c, r, start + sweep, stroke * 1.15)


def draw_refresh(p: QPainter, box: QRectF, alpha: float = 1.0, shadow: bool = True) -> None:
    """Duas setas circulares (alternar modo)."""
    _render_shadowed(p, box, alpha, _draw_refresh_geom, shadow=shadow)


def _draw_chart_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    side = size * 0.98
    sq = QRectF(box.center().x() - side / 2, box.center().y() - side / 2, side, side)
    body = QPainterPath()
    body.addRoundedRect(sq, side * 0.10, side * 0.10)

    bars = QPainterPath()
    bw = side * 0.14
    gap = side * 0.085
    base = sq.bottom() - side * 0.17
    heights = (0.26, 0.50, 0.36)
    total = bw * 3 + gap * 2
    x = sq.center().x() - total / 2
    for h in heights:
        bh = side * h
        bars.addRoundedRect(QRectF(x, base - bh, bw, bh), bw * 0.12, bw * 0.12)
        x += bw + gap
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawPath(body.subtracted(bars))


def draw_chart(p: QPainter, box: QRectF, alpha: float = 1.0, shadow: bool = True) -> None:
    """Quadrado arredondado com tres barras vazadas (estatisticas)."""
    _render_shadowed(p, box, alpha, _draw_chart_geom, shadow=shadow)


def _draw_speaker_geom(p: QPainter, box: QRectF, color: QColor, *, muted: bool) -> None:
    size = min(box.width(), box.height())
    left = box.center().x() - size * 0.5
    top = box.center().y() - size * 0.5

    # Corpo do alto-falante (base retangular + cone trapezoidal)
    cone = QPainterPath()
    cone.moveTo(left + size * 0.12, top + size * 0.37)
    cone.lineTo(left + size * 0.31, top + size * 0.37)
    cone.lineTo(left + size * 0.51, top + size * 0.20)
    cone.lineTo(left + size * 0.51, top + size * 0.80)
    cone.lineTo(left + size * 0.31, top + size * 0.63)
    cone.lineTo(left + size * 0.12, top + size * 0.63)
    cone.closeSubpath()

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawPath(cone)

    # Ondas sonoras (atenuadas quando silenciado)
    wave_color = QColor(color)
    if muted:
        wave_color.setAlphaF(max(0.0, color.alphaF() * 0.28))

    stroke = max(1.4, size * 0.085)
    pen = QPen(wave_color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    origin = QPointF(left + size * 0.52, box.center().y())
    for radius in (size * 0.20, size * 0.34):
        arc_rect = QRectF(origin.x() - radius, origin.y() - radius, 2 * radius, 2 * radius)
        p.drawArc(arc_rect, -42 * 16, 84 * 16)

    if muted:
        slash_pen = QPen(color, max(1.6, size * 0.10))
        slash_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(slash_pen)
        p.drawLine(
            QPointF(left + size * 0.14, top + size * 0.18),
            QPointF(left + size * 0.86, top + size * 0.84),
        )


def draw_speaker(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    muted: bool = False,
    shadow: bool = True,
    color: Optional[QColor] = None,
) -> None:
    """Alto-falante com ondas sonoras (e traco diagonal quando silenciado)."""
    _render_shadowed(
        p,
        box,
        alpha,
        lambda qp, rc, col: _draw_speaker_geom(qp, rc, col, muted=muted),
        shadow=shadow,
        color=color,
    )


def _draw_fullscreen_geom(p: QPainter, box: QRectF, color: QColor, *, is_fullscreen: bool) -> None:
    size = min(box.width(), box.height())
    stroke = max(1.6, size * 0.11)
    pad = size * 0.15
    cx, cy = box.center().x(), box.center().y()
    half = size * 0.5 - pad
    arm = size * 0.23

    pen = QPen(color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    corners = ((-1, -1), (1, -1), (-1, 1), (1, 1))
    for sx, sy in corners:
        path = QPainterPath()
        if not is_fullscreen:
            # Quatro cantos voltados para fora (entrar em tela cheia)
            vx = cx + sx * half
            vy = cy + sy * half
            path.moveTo(vx - sx * arm, vy)
            path.lineTo(vx, vy)
            path.lineTo(vx, vy - sy * arm)
        else:
            # Quatro cantos voltados para dentro (sair da tela cheia)
            vx = cx + sx * (half - arm)
            vy = cy + sy * (half - arm)
            path.moveTo(vx + sx * arm, vy)
            path.lineTo(vx, vy)
            path.lineTo(vx, vy + sy * arm)
        p.drawPath(path)


def draw_fullscreen_corners(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    is_fullscreen: bool = False,
    shadow: bool = True,
) -> None:
    """Moldura de quatro cantos para alternar o modo Tela Cheia."""
    _render_shadowed(
        p,
        box,
        alpha,
        lambda qp, rc, col: _draw_fullscreen_geom(qp, rc, col, is_fullscreen=is_fullscreen),
        shadow=shadow,
    )


def _draw_cursor_geom(p: QPainter, box: QRectF, color: QColor, *, active: bool) -> None:
    size = min(box.width(), box.height())
    left = box.center().x() - size * 0.5
    top = box.center().y() - size * 0.5

    arrow = QPainterPath()
    arrow.moveTo(left + size * 0.22, top + size * 0.14)
    arrow.lineTo(left + size * 0.22, top + size * 0.78)
    arrow.lineTo(left + size * 0.41, top + size * 0.62)
    arrow.lineTo(left + size * 0.54, top + size * 0.86)
    arrow.lineTo(left + size * 0.64, top + size * 0.81)
    arrow.lineTo(left + size * 0.51, top + size * 0.57)
    arrow.lineTo(left + size * 0.76, top + size * 0.57)
    arrow.closeSubpath()

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawPath(arrow)

    if active:
        ring_pen = QPen(color, max(1.4, size * 0.075))
        ring_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(ring_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        rad = size * 0.16
        c = QPointF(left + size * 0.72, top + size * 0.28)
        p.drawArc(QRectF(c.x() - rad, c.y() - rad, rad * 2, rad * 2), -30 * 16, 240 * 16)
    else:
        slash_pen = QPen(color, max(1.6, size * 0.095))
        slash_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(slash_pen)
        p.drawLine(
            QPointF(left + size * 0.16, top + size * 0.20),
            QPointF(left + size * 0.84, top + size * 0.84),
        )


def draw_cursor_control(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    active: bool = True,
    shadow: bool = True,
) -> None:
    """Cursor vetorial para ativar/pausar controle remoto de mouse e teclado."""
    _render_shadowed(
        p,
        box,
        alpha,
        lambda qp, rc, col: _draw_cursor_geom(qp, rc, col, active=active),
        shadow=shadow,
    )


def _draw_gamepad_geom(p: QPainter, box: QRectF, color: QColor, *, active: bool) -> None:
    size = min(box.width(), box.height())
    left = box.center().x() - size * 0.5
    top = box.center().y() - size * 0.5

    # Silhueta ergonomica de gamepad (ponte central + empunhaduras laterais)
    body = QPainterPath()
    body.moveTo(left + size * 0.28, top + size * 0.28)
    body.lineTo(left + size * 0.72, top + size * 0.28)
    body.quadTo(left + size * 0.86, top + size * 0.28, left + size * 0.89, top + size * 0.48)
    body.lineTo(left + size * 0.91, top + size * 0.68)
    body.quadTo(left + size * 0.91, top + size * 0.80, left + size * 0.79, top + size * 0.80)
    body.quadTo(left + size * 0.71, top + size * 0.80, left + size * 0.65, top + size * 0.64)
    body.lineTo(left + size * 0.35, top + size * 0.64)
    body.quadTo(left + size * 0.29, top + size * 0.80, left + size * 0.21, top + size * 0.80)
    body.quadTo(left + size * 0.09, top + size * 0.80, left + size * 0.09, top + size * 0.68)
    body.lineTo(left + size * 0.11, top + size * 0.48)
    body.quadTo(left + size * 0.14, top + size * 0.28, left + size * 0.28, top + size * 0.28)
    body.closeSubpath()

    # Recortes internos: D-Pad a esquerda e botoes de acao a direita
    cutouts = QPainterPath()
    d_cx, d_cy = left + size * 0.30, top + size * 0.46
    arm_w, arm_l = size * 0.055, size * 0.15
    cutouts.addRoundedRect(QRectF(d_cx - arm_w / 2, d_cy - arm_l / 2, arm_w, arm_l), 1.0, 1.0)
    cutouts.addRoundedRect(QRectF(d_cx - arm_l / 2, d_cy - arm_w / 2, arm_l, arm_w), 1.0, 1.0)

    b_cx, b_cy = left + size * 0.70, top + size * 0.46
    dot_r = size * 0.032
    spread = size * 0.068
    for dx, dy in ((0.0, -spread), (0.0, spread), (-spread, 0.0), (spread, 0.0)):
        cutouts.addEllipse(QPointF(b_cx + dx, b_cy + dy), dot_r, dot_r)

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawPath(body.subtracted(cutouts))

    if not active:
        slash_pen = QPen(color, max(1.6, size * 0.095))
        slash_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(slash_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawLine(
            QPointF(left + size * 0.16, top + size * 0.20),
            QPointF(left + size * 0.84, top + size * 0.84),
        )


def draw_gamepad(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    active: bool = True,
    shadow: bool = True,
    color: Optional[QColor] = None,
) -> None:
    """Controle / gamepad vetorial para ativar ou desativar controles remotos."""
    _render_shadowed(
        p,
        box,
        alpha,
        lambda qp, rc, col: _draw_gamepad_geom(qp, rc, col, active=active),
        shadow=shadow,
        color=color,
    )


def _draw_check_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    left = box.center().x() - size * 0.5
    top = box.center().y() - size * 0.5
    pen = QPen(color, max(1.8, size * 0.14))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath()
    path.moveTo(left + size * 0.20, top + size * 0.53)
    path.lineTo(left + size * 0.42, top + size * 0.74)
    path.lineTo(left + size * 0.81, top + size * 0.28)
    p.drawPath(path)


def draw_check(p: QPainter, box: QRectF, alpha: float = 1.0, shadow: bool = True) -> None:
    """Marca de confirmacao (check) vetorial."""
    _render_shadowed(p, box, alpha, _draw_check_geom, shadow=shadow)


def _draw_chip_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    body_s = size * 0.56
    body = QRectF(cx - body_s / 2, cy - body_s / 2, body_s, body_s)
    stroke = max(1.4, size * 0.085)

    pen = QPen(color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(body, size * 0.08, size * 0.08)

    core_s = size * 0.24
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawRoundedRect(QRectF(cx - core_s / 2, cy - core_s / 2, core_s, core_s), size * 0.04, size * 0.04)

    p.setPen(pen)
    pin_len = size * 0.13
    for off in (-body_s * 0.24, body_s * 0.24):
        p.drawLine(QPointF(cx + off, body.top() - pin_len), QPointF(cx + off, body.top()))
        p.drawLine(QPointF(cx + off, body.bottom()), QPointF(cx + off, body.bottom() + pin_len))
        p.drawLine(QPointF(body.left() - pin_len, cy + off), QPointF(body.left(), cy + off))
        p.drawLine(QPointF(body.right(), cy + off), QPointF(body.right() + pin_len, cy + off))


def draw_chip(p: QPainter, box: QRectF, alpha: float = 1.0, shadow: bool = True) -> None:
    """Processador / GPU com pinos simetricos."""
    _render_shadowed(p, box, alpha, _draw_chip_geom, shadow=shadow)


def _draw_display_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    mw, mh = size * 0.78, size * 0.52
    screen = QRectF(cx - mw / 2, cy - size * 0.34, mw, mh)
    stroke = max(1.5, size * 0.09)
    pen = QPen(color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(screen, size * 0.07, size * 0.07)
    p.drawLine(QPointF(cx, screen.bottom()), QPointF(cx, screen.bottom() + size * 0.16))
    p.drawLine(
        QPointF(cx - size * 0.22, screen.bottom() + size * 0.16),
        QPointF(cx + size * 0.22, screen.bottom() + size * 0.16),
    )


def draw_display(p: QPainter, box: QRectF, alpha: float = 1.0, shadow: bool = True) -> None:
    """Monitor / Servidor grafico (Wayland / X11 / Desktop)."""
    _render_shadowed(p, box, alpha, _draw_display_geom, shadow=shadow)


def _draw_shield_geom(p: QPainter, box: QRectF, color: QColor, *, checked: bool) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    top = cy - size * 0.40
    bot = cy + size * 0.42
    hw = size * 0.34

    path = QPainterPath()
    path.moveTo(cx, top)
    path.lineTo(cx + hw, top + size * 0.14)
    path.quadTo(cx + hw, cy + size * 0.18, cx, bot)
    path.quadTo(cx - hw, cy + size * 0.18, cx - hw, top + size * 0.14)
    path.closeSubpath()

    stroke = max(1.5, size * 0.09)
    pen = QPen(color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(path)

    if checked:
        chk = QPainterPath()
        chk.moveTo(cx - size * 0.13, cy + size * 0.01)
        chk.lineTo(cx - size * 0.02, cy + size * 0.13)
        chk.lineTo(cx + size * 0.16, cy - size * 0.09)
        p.drawPath(chk)


def draw_shield(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    checked: bool = False,
    shadow: bool = True,
    color: Optional[QColor] = None,
) -> None:
    """Escudo de seguranca / privilegio administrativo (UAC / Polkit / Firewall)."""
    _render_shadowed(
        p,
        box,
        alpha,
        lambda qp, rc, col: _draw_shield_geom(qp, rc, col, checked=checked),
        shadow=shadow,
        color=color,
    )


def _draw_alert_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    tri = QPainterPath()
    tri.moveTo(cx, cy - size * 0.38)
    tri.lineTo(cx + size * 0.40, cy + size * 0.34)
    tri.lineTo(cx - size * 0.40, cy + size * 0.34)
    tri.closeSubpath()

    stroke = max(1.5, size * 0.09)
    pen = QPen(color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(tri)
    p.drawLine(QPointF(cx, cy - size * 0.10), QPointF(cx, cy + size * 0.10))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawEllipse(QPointF(cx, cy + size * 0.23), stroke * 0.65, stroke * 0.65)


def draw_alert(p: QPainter, box: QRectF, alpha: float = 1.0, shadow: bool = True) -> None:
    """Triangulo de alerta vetorial."""
    _render_shadowed(p, box, alpha, _draw_alert_geom, shadow=shadow)


def _draw_eye_geom(p: QPainter, box: QRectF, color: QColor, *, visible: bool) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    hw = size * 0.42
    hh = size * 0.28
    stroke = max(1.4, size * 0.085)

    pen = QPen(color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    eye = QPainterPath()
    eye.moveTo(cx - hw, cy)
    eye.quadTo(cx, cy - hh * 1.45, cx + hw, cy)
    eye.quadTo(cx, cy + hh * 1.45, cx - hw, cy)
    p.drawPath(eye)

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawEllipse(QPointF(cx, cy), size * 0.13, size * 0.13)

    if not visible:
        slash = QPen(color, max(1.6, size * 0.095))
        slash.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(slash)
        p.drawLine(
            QPointF(cx - size * 0.34, cy - size * 0.30),
            QPointF(cx + size * 0.34, cy + size * 0.30),
        )


def draw_eye(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    visible: bool = True,
    shadow: bool = True,
    color: Optional[QColor] = None,
) -> None:
    """Olho vetorial para alternar Modo Visao Limpa (ocultar interface do cliente)."""
    _render_shadowed(
        p,
        box,
        alpha,
        lambda qp, rc, col: _draw_eye_geom(qp, rc, col, visible=visible),
        shadow=shadow,
        color=color,
    )


def _draw_peers_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    left = box.center().x() - size * 0.5
    top = box.center().y() - size * 0.5

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    # Usuario principal (esquerda-centro)
    p.drawEllipse(QPointF(left + size * 0.38, top + size * 0.33), size * 0.15, size * 0.15)
    body1 = QPainterPath()
    body1.moveTo(left + size * 0.12, top + size * 0.80)
    body1.quadTo(left + size * 0.14, top + size * 0.54, left + size * 0.38, top + size * 0.54)
    body1.quadTo(left + size * 0.62, top + size * 0.54, left + size * 0.64, top + size * 0.80)
    body1.closeSubpath()
    p.drawPath(body1)

    # Segundo par (direita, silhueta secundaria suave)
    sec = QColor(color)
    sec.setAlphaF(max(0.0, min(1.0, sec.alphaF() * 0.72)))
    p.setBrush(sec)
    p.drawEllipse(QPointF(left + size * 0.69, top + size * 0.38), size * 0.12, size * 0.12)
    body2 = QPainterPath()
    body2.moveTo(left + size * 0.58, top + size * 0.78)
    body2.quadTo(left + size * 0.60, top + size * 0.58, left + size * 0.72, top + size * 0.58)
    body2.quadTo(left + size * 0.88, top + size * 0.58, left + size * 0.90, top + size * 0.78)
    body2.closeSubpath()
    p.drawPath(body2)


def draw_peers(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    shadow: bool = False,
    color: Optional[QColor] = None,
) -> None:
    """Icone vetorial de pares / usuarios conectados."""
    _render_shadowed(p, box, alpha, _draw_peers_geom, shadow=shadow, color=color)


def _draw_keyboard_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    w, h = size * 0.86, size * 0.56
    rect = QRectF(cx - w / 2, cy - h / 2, w, h)
    stroke = max(1.2, size * 0.085)

    pen = QPen(color, stroke)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(rect, size * 0.10, size * 0.10)

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    key_w = size * 0.10
    key_h = size * 0.085
    for row_frac in (0.32, 0.54):
        ry = rect.top() + rect.height() * row_frac - key_h / 2
        for col_frac in (0.18, 0.36, 0.54, 0.72):
            rx = rect.left() + rect.width() * col_frac
            p.drawRoundedRect(QRectF(rx, ry, key_w, key_h), 0.8, 0.8)
    # Barra de espaco
    sp_w = rect.width() * 0.44
    p.drawRoundedRect(
        QRectF(cx - sp_w / 2, rect.bottom() - rect.height() * 0.25, sp_w, key_h),
        0.9,
        0.9,
    )


def draw_keyboard(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    shadow: bool = False,
    color: Optional[QColor] = None,
) -> None:
    """Icone vetorial de teclado compacto."""
    _render_shadowed(p, box, alpha, _draw_keyboard_geom, shadow=shadow, color=color)


def _draw_mouse_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    w, h = size * 0.56, size * 0.80
    rect = QRectF(cx - w / 2, cy - h / 2, w, h)
    stroke = max(1.2, size * 0.085)

    pen = QPen(color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(rect, w * 0.48, w * 0.48)
    # Roda de rolagem
    p.drawLine(
        QPointF(cx, rect.top() + h * 0.19),
        QPointF(cx, rect.top() + h * 0.39),
    )


def draw_mouse(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    shadow: bool = False,
    color: Optional[QColor] = None,
) -> None:
    """Icone vetorial de mouse compacto."""
    _render_shadowed(p, box, alpha, _draw_mouse_geom, shadow=shadow, color=color)


def _draw_clipboard_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    w, h = size * 0.62, size * 0.76
    rect = QRectF(cx - w / 2, cy - h / 2 + size * 0.05, w, h)
    stroke = max(1.2, size * 0.085)

    pen = QPen(color, stroke)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(rect, size * 0.08, size * 0.08)

    clip_w = w * 0.48
    clip_h = size * 0.14
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawRoundedRect(QRectF(cx - clip_w / 2, rect.top() - clip_h * 0.45, clip_w, clip_h), 1.5, 1.5)


def draw_clipboard(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    shadow: bool = False,
    color: Optional[QColor] = None,
) -> None:
    """Icone vetorial de area de transferencia (clipboard)."""
    _render_shadowed(p, box, alpha, _draw_clipboard_geom, shadow=shadow, color=color)


def _draw_files_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    left = box.center().x() - size * 0.42
    top = box.center().y() - size * 0.30
    w, h = size * 0.84, size * 0.62
    stroke = max(1.2, size * 0.085)

    path = QPainterPath()
    path.moveTo(left, top + size * 0.08)
    path.lineTo(left + w * 0.36, top + size * 0.08)
    path.lineTo(left + w * 0.46, top + size * 0.20)
    path.lineTo(left + w, top + size * 0.20)
    path.lineTo(left + w, top + h)
    path.lineTo(left, top + h)
    path.closeSubpath()

    pen = QPen(color, stroke)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(path)


def draw_files(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    shadow: bool = False,
    color: Optional[QColor] = None,
) -> None:
    """Icone vetorial de pasta / envio de arquivos P2P."""
    _render_shadowed(p, box, alpha, _draw_files_geom, shadow=shadow, color=color)


def _draw_lock_revoke_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    rad = size * 0.36
    stroke = max(1.4, size * 0.11)
    pen = QPen(color, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawEllipse(QPointF(cx, cy), rad, rad)
    d = rad * 0.68
    p.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))


def draw_lock_revoke(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    shadow: bool = False,
    color: Optional[QColor] = None,
) -> None:
    """Icone discreto de revogacao imediata de controle remoto."""
    _render_shadowed(p, box, alpha, _draw_lock_revoke_geom, shadow=shadow, color=color)


def _draw_stop_square_geom(p: QPainter, box: QRectF, color: QColor) -> None:
    size = min(box.width(), box.height())
    cx, cy = box.center().x(), box.center().y()
    s = size * 0.48
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)
    p.drawRoundedRect(QRectF(cx - s / 2, cy - s / 2, s, s), size * 0.10, size * 0.10)


def draw_stop_square(
    p: QPainter,
    box: QRectF,
    alpha: float = 1.0,
    shadow: bool = False,
    color: Optional[QColor] = None,
) -> None:
    """Quadrado arredondado discreto para encerrar transmissao."""
    _render_shadowed(p, box, alpha, _draw_stop_square_geom, shadow=shadow, color=color)
