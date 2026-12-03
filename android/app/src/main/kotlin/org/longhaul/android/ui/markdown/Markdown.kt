package org.longhaul.android.ui.markdown

import org.commonmark.ext.autolink.AutolinkExtension
import org.commonmark.ext.gfm.strikethrough.StrikethroughExtension
import org.commonmark.ext.gfm.tables.TablesExtension
import org.commonmark.ext.task.list.items.TaskListItemsExtension
import org.commonmark.node.FencedCodeBlock
import org.commonmark.node.Node
import org.commonmark.parser.Parser

private val extensions = listOf(
    TablesExtension.create(), StrikethroughExtension.create(), AutolinkExtension.create(), TaskListItemsExtension.create(),
)
private val parser: Parser = Parser.builder().extensions(extensions).build()

internal fun parseMarkdown(text: String): Node = parser.parse(text)

internal fun Node.children(): List<Node> = generateSequence(firstChild) { it.next }.toList()

internal fun FencedCodeBlock.language(): String = info.orEmpty().trim().substringBefore(' ').lowercase()

/** A diagram is drawn once its message has finished, or once its closing fence has arrived. */
internal fun FencedCodeBlock.drawable(streaming: Boolean): Boolean =
    language() == "mermaid" && literal.isNotBlank() && (!streaming || closingFenceLength != null)

/** Message text comes from agents and the pages they read, so only ordinary web and mail links open. */
internal fun safeLink(destination: String): String? =
    destination.takeIf { link -> listOf("https://", "http://", "mailto:").any { link.startsWith(it, ignoreCase = true) } }
