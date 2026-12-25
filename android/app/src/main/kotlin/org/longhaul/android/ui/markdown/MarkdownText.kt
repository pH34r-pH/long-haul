package org.longhaul.android.ui.markdown

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import org.commonmark.ext.gfm.tables.TableBlock
import org.commonmark.ext.gfm.tables.TableCell
import org.commonmark.ext.gfm.tables.TableRow
import org.commonmark.ext.task.list.items.TaskListItemMarker
import org.commonmark.node.BlockQuote
import org.commonmark.node.FencedCodeBlock
import org.commonmark.node.Heading
import org.commonmark.node.HtmlBlock
import org.commonmark.node.IndentedCodeBlock
import org.commonmark.node.ListBlock
import org.commonmark.node.ListItem
import org.commonmark.node.Node
import org.commonmark.node.OrderedList
import org.commonmark.node.Paragraph
import org.commonmark.node.ThematicBreak
import org.longhaul.android.ui.theme.Sharp
import org.longhaul.android.ui.theme.Size
import org.longhaul.android.ui.theme.Space

private data class Rendering(val streaming: Boolean, val keepLineBreaks: Boolean)

/** Markdown with GitHub tables, task lists and Mermaid diagrams. [streaming] marks a message still being written. */
@Composable
internal fun MarkdownText(text: String, modifier: Modifier = Modifier, streaming: Boolean = false, keepLineBreaks: Boolean = false) {
    val document = remember(text) { parseMarkdown(text) }
    Blocks(document, Rendering(streaming, keepLineBreaks), modifier)
}

@Composable
private fun Blocks(parent: Node, how: Rendering, modifier: Modifier = Modifier) {
    Column(modifier, verticalArrangement = Arrangement.spacedBy(Space.base)) {
        for (node in parent.children()) Block(node, how)
    }
}

@Composable
private fun Block(node: Node, how: Rendering) {
    when (node) {
        is Paragraph -> Inline(node, how, MaterialTheme.typography.bodyLarge)
        is Heading -> Inline(node, how, headingStyle(node.level))
        is ListBlock -> ListItems(node, how)
        is TableBlock -> Table(node, how)
        is ThematicBreak -> HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
        is BlockQuote -> Quote(node, how)
        else -> Literal(node, how)
    }
}

@Composable
private fun Literal(node: Node, how: Rendering) {
    when (node) {
        is FencedCodeBlock ->
            if (node.drawable(how.streaming)) MermaidDiagram(node.literal) else CodeBlock(node.literal, node.language())
        is IndentedCodeBlock -> CodeBlock(node.literal, "")
        is HtmlBlock -> CodeBlock(node.literal, "html")
        // Task markers are drawn as the list bullet.
        !is TaskListItemMarker -> Blocks(node, how)
    }
}

@Composable
private fun headingStyle(level: Int): TextStyle = when (level) {
    1 -> MaterialTheme.typography.titleLarge
    2 -> MaterialTheme.typography.titleMedium.copy(fontSize = 18.sp)
    else -> MaterialTheme.typography.titleMedium
}.copy(fontWeight = FontWeight.SemiBold)

@Composable
private fun Inline(node: Node, how: Rendering, style: TextStyle, modifier: Modifier = Modifier) {
    val look = InlineLook(MaterialTheme.colorScheme.primary, MaterialTheme.colorScheme.surfaceContainerHigh, how.keepLineBreaks)
    Text(remember(node, look) { inlineText(node, look) }, style = style, modifier = modifier)
}

@Composable
private fun ListItems(list: ListBlock, how: Rendering) {
    val start = (list as? OrderedList)?.markerStartNumber
    Column(verticalArrangement = Arrangement.spacedBy(Space.tight)) {
        list.children().filterIsInstance<ListItem>().forEachIndexed { index, item ->
            Row {
                Text(marker(item, start?.plus(index)), modifier = Modifier.padding(start = Space.tight, end = Space.base))
                Blocks(item, how, Modifier.weight(1f))
            }
        }
    }
}

private fun marker(item: ListItem, number: Int?): String {
    val task = item.children().filterIsInstance<TaskListItemMarker>().firstOrNull()
    return when {
        task != null -> if (task.isChecked) "☑" else "☐"
        number == null -> "•"
        else -> "$number."
    }
}

@Composable
private fun Quote(quote: BlockQuote, how: Rendering) {
    Row(Modifier.height(IntrinsicSize.Min)) {
        Box(Modifier.width(Space.hair).fillMaxHeight().background(MaterialTheme.colorScheme.outline))
        Blocks(quote, how, Modifier.padding(start = Space.inner))
    }
}

@Composable
internal fun CodeBlock(code: String, language: String) {
    val colors = MaterialTheme.colorScheme
    Column(Modifier.fillMaxWidth().clip(Sharp).background(colors.surfaceContainerHigh).border(Size.rail, colors.outlineVariant, Sharp)) {
        if (language.isNotEmpty()) {
            Text(language.uppercase(), style = MaterialTheme.typography.labelSmall, color = colors.onSurfaceVariant,
                modifier = Modifier.padding(start = Space.inner, top = Space.base))
        }
        Text(code.trimEnd('\n'), fontFamily = FontFamily.Monospace, style = MaterialTheme.typography.bodySmall, softWrap = false,
            modifier = Modifier.horizontalScroll(rememberScrollState()).padding(horizontal = Space.inner, vertical = Space.base))
    }
}

@Composable
private fun Table(table: TableBlock, how: Rendering) {
    val rows = table.children().flatMap { it.children() }.filterIsInstance<TableRow>()
    val widths = columnWidths(rows)
    Column(Modifier.horizontalScroll(rememberScrollState())) {
        for (row in rows) {
            TableLine(row, widths, how)
            HorizontalDivider(Modifier.width(widths.sum().dp), color = MaterialTheme.colorScheme.outlineVariant)
        }
    }
}

@Composable
private fun TableLine(row: TableRow, widths: List<Int>, how: Rendering) {
    Row {
        row.children().filterIsInstance<TableCell>().forEachIndexed { column, cell ->
            val style = MaterialTheme.typography.bodyMedium
            Inline(cell, how, if (cell.isHeader) style.copy(fontWeight = FontWeight.SemiBold) else style,
                Modifier.width(widths[column].dp).padding(Space.base))
        }
    }
}

/** One width per column, from its longest cell, so rows line up. Wide tables scroll sideways. */
private fun columnWidths(rows: List<TableRow>): List<Int> {
    val lengths = rows.map { row -> row.children().map { inlineText(it, InlineLook()).length } }
    val columns = lengths.maxOfOrNull { it.size } ?: 0
    return List(columns) { column -> (lengths.maxOf { it.getOrElse(column) { 0 } } * 8 + 20).coerceIn(64, 240) }
}
