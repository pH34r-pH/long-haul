package org.longhaul.android.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color

// Mint marks live work; amber (tertiary) marks anything that needs the person.
private val dark = darkColorScheme(
    primary = Color(0xFF7CE5C8), onPrimary = Color(0xFF0F2A24),
    primaryContainer = Color(0xFF173A33), onPrimaryContainer = Color(0xFFCFF4E9),
    secondaryContainer = Color(0xFF213E38), onSecondaryContainer = Color(0xFFE6F4EE),
    tertiary = Color(0xFFF2B866), onTertiary = Color(0xFF2B1E08),
    tertiaryContainer = Color(0xFF2E2618), onTertiaryContainer = Color(0xFFF0E2C8),
    background = Color(0xFF10191F), onBackground = Color(0xFFF0F4F5),
    surface = Color(0xFF10191F), onSurface = Color(0xFFF0F4F5),
    surfaceContainer = Color(0xFF17242C), surfaceContainerHigh = Color(0xFF22343E),
    surfaceContainerLow = Color(0xFF121D24), onSurfaceVariant = Color(0xFFA7B6BF),
    outline = Color(0xFF5C6F7A), outlineVariant = Color(0xFF2A3B45),
)

private val light = lightColorScheme(
    primary = Color(0xFF086B57), onPrimary = Color.White,
    primaryContainer = Color(0xFFCFEFE6), onPrimaryContainer = Color(0xFF0E3B31),
    secondaryContainer = Color(0xFFDCEFE8), onSecondaryContainer = Color(0xFF152936),
    tertiary = Color(0xFF7A4F00), onTertiary = Color.White,
    tertiaryContainer = Color(0xFFFCEBCB), onTertiaryContainer = Color(0xFF3A2700),
    background = Color(0xFFF6F9F8), onBackground = Color(0xFF152936),
    surface = Color(0xFFF6F9F8), onSurface = Color(0xFF152936),
    surfaceContainer = Color(0xFFEDF3F1), surfaceContainerHigh = Color(0xFFE2EBE8),
    surfaceContainerLow = Color(0xFFF1F5F4), onSurfaceVariant = Color(0xFF475E69),
    outline = Color(0xFF617C88), outlineVariant = Color(0xFFC9D6D2),
)

@Composable
internal fun LongHaulTheme(content: @Composable () -> Unit) {
    MaterialTheme(colorScheme = if (isSystemInDarkTheme()) dark else light, content = content)
}
