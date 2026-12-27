package org.longhaul.android.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.ColorScheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Shapes
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.em
import androidx.compose.ui.unit.sp

/**
 * The accent marks live work and actions; the signal (tertiary) marks anything that needs the person.
 * `outlineVariant` is the 1dp rail between things; `outline` is the stronger edge of a control.
 */
internal fun Instrument.scheme(dark: Boolean): ColorScheme = (if (dark) darkColorScheme() else lightColorScheme()).copy(
    primary = accent, onPrimary = onFill, primaryContainer = accentWash, onPrimaryContainer = accentStrong,
    inversePrimary = accent,
    secondary = accentStrong, onSecondary = onFill, secondaryContainer = accentWash, onSecondaryContainer = ink,
    tertiary = signal, onTertiary = onFill, tertiaryContainer = signalWash, onTertiaryContainer = ink,
    error = danger, onError = onFill, errorContainer = dangerWash, onErrorContainer = ink,
    background = bg, onBackground = ink, surface = bg, onSurface = ink,
    surfaceVariant = recessed, onSurfaceVariant = muted, surfaceTint = accent,
    inverseSurface = ink, inverseOnSurface = bg,
    surfaceBright = surface, surfaceDim = recessed,
    surfaceContainerLowest = bg, surfaceContainerLow = surface, surfaceContainer = surface,
    surfaceContainerHigh = recessed, surfaceContainerHighest = recessed,
    outline = muted, outlineVariant = line,
)

/** Figures share one width, so counts, sizes and times don't shift as they update. */
private const val TABULAR = "tnum"

private fun text(size: Int, line: Int, weight: FontWeight = FontWeight.Normal, tracking: TextUnit = 0.sp) = TextStyle(
    fontFamily = FontFamily.SansSerif, fontSize = size.sp, lineHeight = line.sp, fontWeight = weight,
    letterSpacing = tracking, fontFeatureSettings = TABULAR,
)

private fun meta(size: Int, line: Int) = TextStyle(
    fontFamily = FontFamily.Monospace, fontSize = size.sp, lineHeight = line.sp, fontWeight = FontWeight.Bold,
    letterSpacing = 0.1.em, fontFeatureSettings = TABULAR,
)

// Prose (bodyLarge) follows the expressive track; everything else is productive. The small labels are the metadata rail.
private val type = Typography(
    displayLarge = text(40, 44, FontWeight.SemiBold, (-0.03).em),
    displayMedium = text(36, 40, FontWeight.SemiBold, (-0.03).em),
    displaySmall = text(32, 36, FontWeight.SemiBold, (-0.03).em),
    headlineLarge = text(28, 32, FontWeight.SemiBold, (-0.02).em),
    headlineMedium = text(24, 28, FontWeight.SemiBold, (-0.02).em),
    headlineSmall = text(20, 24, FontWeight.SemiBold, (-0.02).em),
    titleLarge = text(20, 26, FontWeight.SemiBold, (-0.01).em),
    titleMedium = text(16, 22, FontWeight.SemiBold),
    titleSmall = text(14, 20, FontWeight.SemiBold),
    bodyLarge = text(16, 25),
    bodyMedium = text(14, 20),
    bodySmall = text(13, 18),
    labelLarge = text(14, 20, FontWeight.SemiBold),
    labelMedium = meta(12, 16),
    labelSmall = meta(11, 16),
)

private val shapes = Shapes(extraSmall = Sharp, small = Sharp, medium = Sharp, large = Sharp, extraLarge = Sharp)

@Composable
internal fun LongHaulTheme(content: @Composable () -> Unit) {
    val dark = isSystemInDarkTheme()
    MaterialTheme(colorScheme = if (dark) darkScheme else lightScheme, shapes = shapes, typography = type, content = content)
}

private val darkScheme = instrumentDark.scheme(dark = true)
private val lightScheme = instrumentLight.scheme(dark = false)
