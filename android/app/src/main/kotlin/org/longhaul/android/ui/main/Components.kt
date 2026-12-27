package org.longhaul.android.ui.main

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.Button
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.IconButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TextField
import androidx.compose.material3.TextFieldDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.style.TextOverflow
import org.longhaul.android.ui.theme.LhIcons
import org.longhaul.android.ui.theme.Sharp
import org.longhaul.android.ui.theme.Size
import org.longhaul.android.ui.theme.Space

/** The metadata rail: status, counts, times and identifiers in uppercase monospace. */
@Composable
internal fun MetaText(text: String, modifier: Modifier = Modifier, color: Color = MaterialTheme.colorScheme.onSurfaceVariant) {
    Text(text.uppercase(), modifier = modifier, color = color, style = MaterialTheme.typography.labelSmall)
}

@Composable
internal fun SectionLabel(text: String, color: Color = MaterialTheme.colorScheme.onSurfaceVariant) {
    MetaText(text, Modifier.padding(top = Space.block, bottom = Space.base), color)
}

@Composable
internal fun StatusDot(color: Color) {
    Box(Modifier.size(Space.base).clip(CircleShape).background(color))
}

@Composable
internal fun ErrorLine(text: String) {
    Text(text, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall,
        modifier = Modifier.padding(vertical = Space.tight))
}

/** The 1dp line that separates regions and rows. */
@Composable
internal fun Rail(modifier: Modifier = Modifier) {
    HorizontalDivider(modifier, thickness = Size.rail, color = MaterialTheme.colorScheme.outlineVariant)
}

/** A flat, sharp-cornered region edged by a rail. Tappable when [onClick] is given. */
@Composable
internal fun Panel(
    modifier: Modifier = Modifier, onClick: (() -> Unit)? = null, color: Color = MaterialTheme.colorScheme.surfaceContainer,
    edge: Color = MaterialTheme.colorScheme.outlineVariant, content: @Composable ColumnScope.() -> Unit,
) {
    val border = BorderStroke(Size.rail, edge)
    val body = @Composable {
        Column(Modifier.fillMaxWidth().padding(Space.block), verticalArrangement = Arrangement.spacedBy(Space.tight), content = content)
    }
    if (onClick == null) Surface(modifier.fillMaxWidth(), shape = Sharp, color = color, border = border, content = body)
    else Surface(onClick, modifier.fillMaxWidth().heightIn(min = Size.touch), shape = Sharp, color = color, border = border, content = body)
}

@Composable
internal fun PrimaryButton(onClick: () -> Unit, modifier: Modifier = Modifier, enabled: Boolean = true, content: @Composable RowScope.() -> Unit) {
    Button(onClick, modifier.heightIn(min = Size.touch), enabled, shape = Sharp, content = content)
}

@Composable
internal fun SecondaryButton(
    onClick: () -> Unit, modifier: Modifier = Modifier, enabled: Boolean = true, content: @Composable RowScope.() -> Unit,
) {
    OutlinedButton(onClick, modifier.heightIn(min = Size.touch), enabled, shape = Sharp,
        border = BorderStroke(Size.rail, if (enabled) MaterialTheme.colorScheme.outline else MaterialTheme.colorScheme.outlineVariant),
        contentPadding = PaddingValues(horizontal = Space.block, vertical = Space.base), content = content)
}

@Composable
internal fun QuietButton(onClick: () -> Unit, modifier: Modifier = Modifier, enabled: Boolean = true, content: @Composable RowScope.() -> Unit) {
    TextButton(onClick, modifier.heightIn(min = Size.touch), enabled, shape = Sharp,
        contentPadding = PaddingValues(horizontal = Space.inner, vertical = Space.base), content = content)
}

@Composable
internal fun TopBar(title: String, subtitle: String?, onBack: () -> Unit) {
    Column {
        Row(Modifier.fillMaxWidth().padding(start = Space.tight, end = Space.block, top = Space.base, bottom = Space.base),
            verticalAlignment = Alignment.CenterVertically) {
            IconButton(onClick = onBack, modifier = Modifier.size(Size.touch)) { Icon(LhIcons.Back, contentDescription = "Back") }
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(Space.hair)) {
                Text(title, style = MaterialTheme.typography.titleMedium, maxLines = 1, overflow = TextOverflow.Ellipsis)
                subtitle?.let {
                    Text(it.uppercase(), style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant,
                        maxLines = 1, overflow = TextOverflow.Ellipsis)
                }
            }
        }
        Rail()
    }
}

/** Something that needs the person, in the signal colour. */
@Composable
internal fun Banner(text: String) {
    val colors = MaterialTheme.colorScheme
    Surface(color = colors.tertiaryContainer, contentColor = colors.tertiary, shape = Sharp, border = BorderStroke(Size.rail, colors.tertiary),
        modifier = Modifier.fillMaxWidth().padding(horizontal = Space.block, vertical = Space.tight)) {
        Text(text, style = MaterialTheme.typography.bodyMedium, modifier = Modifier.padding(horizontal = Space.inner, vertical = Space.base))
    }
}

/** The input used for new work and replies, with what it will run on and a send button underneath. */
@Composable
internal fun Composer(
    value: String, onValueChange: (String) -> Unit, placeholder: String, sending: Boolean, onSend: () -> Unit,
    controls: @Composable () -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    Surface(color = colors.surfaceContainer, shape = Sharp, border = BorderStroke(Size.rail, colors.outline),
        modifier = Modifier.fillMaxWidth().padding(horizontal = Space.block, vertical = Space.base)) {
        Column(Modifier.padding(horizontal = Space.tight)) {
            TextField(
                value = value, onValueChange = onValueChange, modifier = Modifier.fillMaxWidth().heightIn(min = Size.touch),
                placeholder = { Text(placeholder) }, maxLines = 5, enabled = !sending,
                colors = TextFieldDefaults.colors(
                    focusedContainerColor = Color.Transparent, unfocusedContainerColor = Color.Transparent,
                    disabledContainerColor = Color.Transparent, focusedIndicatorColor = Color.Transparent,
                    unfocusedIndicatorColor = Color.Transparent, disabledIndicatorColor = Color.Transparent,
                ),
            )
            Row(Modifier.padding(bottom = Space.tight), verticalAlignment = Alignment.CenterVertically) {
                Box(Modifier.weight(1f)) { controls() }
                SendButton(value.isNotBlank() && !sending, sending, onSend)
            }
        }
    }
}

@Composable
private fun SendButton(ready: Boolean, sending: Boolean, onSend: () -> Unit) {
    FilledIconButton(
        onClick = onSend, enabled = ready, modifier = Modifier.size(Size.touch), shape = Sharp,
        colors = IconButtonDefaults.filledIconButtonColors(
            disabledContainerColor = MaterialTheme.colorScheme.surfaceContainerHigh,
            disabledContentColor = MaterialTheme.colorScheme.onSurfaceVariant,
        ),
    ) { Icon(LhIcons.Send, contentDescription = if (sending) "Sending" else "Send") }
}

/** A labelled dropdown; `label` is announced with the current value. */
@Composable
internal fun <T> Picker(label: String, current: String?, options: List<T>, name: (T) -> String, select: (T) -> Unit) {
    var open by remember { mutableStateOf(false) }
    Box(Modifier.fillMaxWidth()) {
        SecondaryButton(onClick = { open = true }, enabled = options.isNotEmpty(), modifier = Modifier.fillMaxWidth()) {
            Column(Modifier.weight(1f)) {
                MetaText(label)
                Text(current ?: "Choose", maxLines = 1, overflow = TextOverflow.Ellipsis)
            }
            Icon(LhIcons.Down, contentDescription = null, modifier = Modifier.size(Size.icon))
        }
        DropdownMenu(expanded = open, onDismissRequest = { open = false }) {
            for (option in options) DropdownMenuItem(text = { Text(name(option)) }, onClick = { open = false; select(option) })
        }
    }
}

internal val Gap = Arrangement.spacedBy(Space.base)
