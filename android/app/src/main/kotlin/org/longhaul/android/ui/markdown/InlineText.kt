package org.longhaul.android.ui.markdown

import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.LinkAnnotation
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextLinkStyles
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.text.withLink
import androidx.compose.ui.text.withStyle
import org.commonmark.ext.gfm.strikethrough.Strikethrough
import org.commonmark.node.Code
import org.commonmark.node.Emphasis
import org.commonmark.node.HardLineBreak
import org.commonmark.node.HtmlInline
import org.commonmark.node.Image
import org.commonmark.node.Link
import org.commonmark.node.Node
import org.commonmark.node.SoftLineBreak
import org.commonmark.node.StrongEmphasis
import org.commonmark.node.Text

internal data class InlineLook(
    val link: Color = Color.Unspecified, val code: Color = Color.Unspecified, val keepLineBreaks: Boolean = false,
)

/** The inline content of a paragraph, heading or table cell as styled text. */
internal fun inlineText(parent: Node, look: InlineLook): AnnotatedString = buildAnnotatedString { appendChildren(parent, look) }

private fun AnnotatedString.Builder.appendChildren(parent: Node, look: InlineLook) {
    for (node in parent.children()) appendNode(node, look)
}

private fun AnnotatedString.Builder.appendNode(node: Node, look: InlineLook) {
    when (node) {
        is Text -> append(node.literal)
        is Code -> withStyle(SpanStyle(fontFamily = FontFamily.Monospace, background = look.code)) { append(node.literal) }
        is HtmlInline -> append(node.literal)
        is SoftLineBreak -> append(if (look.keepLineBreaks) "\n" else " ")
        is HardLineBreak -> append("\n")
        else -> appendSpan(node, look)
    }
}

private fun AnnotatedString.Builder.appendSpan(node: Node, look: InlineLook) {
    when (node) {
        is Link -> appendLink(node, node.destination, look)
        // Remote images are not fetched; the description links to them instead.
        is Image -> appendLink(node, node.destination, look)
        else -> withStyle(emphasis(node)) { appendChildren(node, look) }
    }
}

private fun emphasis(node: Node): SpanStyle = when (node) {
    is StrongEmphasis -> SpanStyle(fontWeight = FontWeight.Bold)
    is Emphasis -> SpanStyle(fontStyle = FontStyle.Italic)
    is Strikethrough -> SpanStyle(textDecoration = TextDecoration.LineThrough)
    else -> SpanStyle()
}

private fun AnnotatedString.Builder.appendLink(node: Node, destination: String, look: InlineLook) {
    val label: AnnotatedString.Builder.() -> Unit = { if (node.firstChild == null) append(destination) else appendChildren(node, look) }
    val target = safeLink(destination) ?: return label()
    val styles = TextLinkStyles(SpanStyle(color = look.link, textDecoration = TextDecoration.Underline))
    withLink(LinkAnnotation.Url(target, styles)) { label() }
}
