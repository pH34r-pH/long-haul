package org.longhaul.android.ui.markdown

import org.commonmark.ext.gfm.tables.TableBlock
import org.commonmark.node.FencedCodeBlock
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class MarkdownTest {
    private fun fence(text: String) = parseMarkdown(text).children().filterIsInstance<FencedCodeBlock>().single()

    @Test fun readsGitHubTables() {
        assertTrue(parseMarkdown("| a | b |\n|---|---|\n| 1 | 2 |").firstChild is TableBlock)
    }

    @Test fun drawsMermaidOnceItIsComplete() {
        assertTrue(fence("```mermaid\ngraph TD; A-->B\n```").drawable(streaming = true))
        assertFalse(fence("```mermaid\ngraph TD; A-->").drawable(streaming = true))
        assertTrue(fence("```Mermaid\ngraph TD; A-->B").drawable(streaming = false))
        assertFalse(fence("```kotlin\nval a = 1\n```").drawable(streaming = false))
    }

    @Test fun opensOnlyWebAndMailLinks() {
        assertEquals("https://example.com", safeLink("https://example.com"))
        for (bad in listOf("longhaul://return", "intent://x#Intent;end", "file:///etc/hosts", "javascript:alert(1)", "relative.md")) {
            assertNull(safeLink(bad))
        }
    }
}
