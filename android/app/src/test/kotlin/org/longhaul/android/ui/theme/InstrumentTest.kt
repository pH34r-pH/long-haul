package org.longhaul.android.ui.theme

import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.luminance
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class InstrumentTest {
    private fun contrast(a: Color, b: Color): Float {
        val (dark, light) = listOf(a.luminance(), b.luminance()).sorted()
        return (light + 0.05f) / (dark + 0.05f)
    }

    private fun assertReadable(name: String, text: Color, ground: Color) {
        val ratio = contrast(text, ground)
        assertTrue("$name is $ratio:1", ratio >= 4.5f)
    }

    @Test fun textIsReadableOnEveryGroundItIsUsedOn() {
        for ((polarity, tokens) in listOf("dark" to instrumentDark, "light" to instrumentLight)) with(tokens) {
            for ((name, ground) in listOf("bg" to bg, "surface" to surface, "recessed" to recessed)) {
                assertReadable("$polarity ink on $name", ink, ground)
                assertReadable("$polarity muted on $name", muted, ground)
            }
            for ((name, ground) in listOf("bg" to bg, "surface" to surface)) {
                assertReadable("$polarity accent on $name", accent, ground)
                assertReadable("$polarity signal on $name", signal, ground)
                assertReadable("$polarity danger on $name", danger, ground)
            }
            assertReadable("$polarity signal banner", signal, signalWash)
            assertReadable("$polarity muted on selection", muted, accentWash)
            assertReadable("$polarity accent on selection", accentStrong, accentWash)
            assertReadable("$polarity button label", onFill, accent)
        }
    }

    @Test fun schemeKeepsOneAccentAndOneSignal() {
        val scheme = instrumentDark.scheme(dark = true)
        assertEquals(instrumentDark.accent, scheme.primary)
        assertEquals(instrumentDark.signal, scheme.tertiary)
        assertEquals(instrumentDark.bg, scheme.background)
        assertEquals(instrumentDark.line, scheme.outlineVariant)
    }

    @Test fun touchTargetsMeetTheMinimum() {
        assertTrue(Size.touch.value >= 48f)
    }
}
