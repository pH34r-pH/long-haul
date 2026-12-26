package org.longhaul.android.ui.theme

import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.compositeOver
import androidx.compose.ui.unit.dp
import dev.ph34r.design.HouseTokens
import dev.ph34r.design.HouseTokens.InstrumentDark as Dark
import dev.ph34r.design.HouseTokens.InstrumentLight as Light

// The shared "instrument" register: colours, spacing and geometry from the house style tokens (tokens.json, tokens.css).

/** One polarity of the register. */
internal data class Instrument(
    val bg: Color, val surface: Color, val recessed: Color, val ink: Color, val muted: Color, val line: Color,
    val accent: Color, val accentStrong: Color, val accentWash: Color, val signal: Color, val signalWash: Color,
    val danger: Color, val dangerWash: Color, val onFill: Color,
)

// The washes are the tokens' soft tints flattened onto `surface`, so text contrast on them can be measured.
internal val instrumentDark = Instrument(
    bg = Dark.bg, surface = Dark.surface, recessed = Dark.surfaceRecessed,
    ink = Dark.ink, muted = Dark.muted, line = Dark.line,
    accent = Dark.accent, accentStrong = Dark.accentStrong, accentWash = Dark.accentSoft.compositeOver(Dark.surface),
    signal = Dark.signal, signalWash = Dark.signal.copy(alpha = .14f).compositeOver(Dark.surface),
    danger = Dark.danger, dangerWash = Dark.danger.copy(alpha = .14f).compositeOver(Dark.surface), onFill = Dark.onAccent,
)

internal val instrumentLight = Instrument(
    bg = Light.bg, surface = Light.surface, recessed = Light.surfaceRecessed,
    ink = Light.ink, muted = Light.muted, line = Light.line,
    accent = Light.accent, accentStrong = Light.accentStrong, accentWash = Light.accentSoft.compositeOver(Light.surface),
    signal = Light.signal, signalWash = Light.signal.copy(alpha = .12f).compositeOver(Light.surface),
    danger = Light.danger, dangerWash = Light.danger.copy(alpha = .12f).compositeOver(Light.surface), onFill = Light.onAccent,
)

/** The spacing ladder. Nothing in the app is spaced off it. */
internal object Space {
    val hair = HouseTokens.sp1
    val tight = HouseTokens.sp2
    val base = HouseTokens.sp3
    val inner = HouseTokens.sp4
    val block = HouseTokens.sp5
    val section = HouseTokens.sp6
    val major = HouseTokens.sp7
}

internal object Size {
    val rail = HouseTokens.rail
    /** Smallest height of anything that can be tapped. */
    val touch = HouseTokens.touchAndroid
    val icon = HouseTokens.sp5
    /** Window widths where the navigation rail and the second pane appear. */
    val medium = HouseTokens.medium
    val expanded = HouseTokens.expanded
    val listPane = 360.dp
    val content = 740.dp
}

internal val Sharp = RoundedCornerShape(HouseTokens.radiusSharp)
