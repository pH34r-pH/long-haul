package org.longhaul.android.ui.theme

import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp

// The shared "instrument" register: colours, spacing and geometry from the house style tokens (tokens.json, tokens.css).

/** One polarity of the register. */
internal data class Instrument(
    val bg: Color, val surface: Color, val recessed: Color, val ink: Color, val muted: Color, val line: Color,
    val accent: Color, val accentStrong: Color, val accentWash: Color, val signal: Color, val signalWash: Color,
    val danger: Color, val dangerWash: Color, val onFill: Color,
)

// The washes are the tokens' soft tints flattened onto `surface`, so text contrast on them can be measured.
internal val instrumentDark = Instrument(
    bg = Color(0xFF00070D), surface = Color(0xFF041526), recessed = Color(0xFF001220),
    ink = Color(0xFFEDF7FF), muted = Color(0xFF9ABBD1), line = Color(0x3D5BBEFF),
    accent = Color(0xFF29A7FF), accentStrong = Color(0xFF69C6FF), accentWash = Color(0xFF092944),
    signal = Color(0xFFF3B63A), signalWash = Color(0xFF262C29),
    danger = Color(0xFFFF6B6B), dangerWash = Color(0xFF272130), onFill = Color(0xFF00070D),
)

internal val instrumentLight = Instrument(
    bg = Color(0xFFF4F9FD), surface = Color(0xFFFFFFFF), recessed = Color(0xFFE8F2FA),
    ink = Color(0xFF041A2E), muted = Color(0xFF41617A), line = Color(0x38084A7A),
    accent = Color(0xFF006CE0), accentStrong = Color(0xFF0055B3), accentWash = Color(0xFFE0EDFB),
    signal = Color(0xFF925019), signalWash = Color(0xFFF2EAE3),
    danger = Color(0xFFB42318), dangerWash = Color(0xFFF6E5E3), onFill = Color(0xFFFFFFFF),
)

/** The spacing ladder. Nothing in the app is spaced off it. */
internal object Space {
    val hair = 2.dp
    val tight = 4.dp
    val base = 8.dp
    val inner = 12.dp
    val block = 16.dp
    val section = 24.dp
    val major = 32.dp
}

internal object Size {
    val rail = 1.dp
    /** Smallest height of anything that can be tapped. */
    val touch = 48.dp
    val icon = 16.dp
    /** Window widths where the navigation rail and the second pane appear. */
    val medium = 600.dp
    val expanded = 840.dp
    val listPane = 360.dp
    val content = 740.dp
}

internal val Sharp = RoundedCornerShape(2.dp)
