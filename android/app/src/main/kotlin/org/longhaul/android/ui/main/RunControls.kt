package org.longhaul.android.ui.main

import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import org.longhaul.android.data.Model
import org.longhaul.android.data.Selection
import org.longhaul.android.data.effortLabel
import org.longhaul.android.data.effortOf
import org.longhaul.android.data.matches
import org.longhaul.android.data.select
import org.longhaul.android.data.summary
import org.longhaul.android.ui.theme.LhIcons

/** The model and effort choices that sit with a message being written. */
@Composable
internal fun RunControls(models: List<Model>, run: Selection?, enabled: Boolean, choose: (Selection) -> Unit) {
    val model = models.firstOrNull { it.matches(run) }
    Row(verticalAlignment = Alignment.CenterVertically) {
        Box(Modifier.weight(1f, fill = false)) { ModelMenu(models, run, enabled, choose) }
        if (model?.effort != null) EffortMenu(model, run, enabled, choose)
    }
}

@Composable
private fun ModelMenu(models: List<Model>, run: Selection?, enabled: Boolean, choose: (Selection) -> Unit) {
    val model = models.firstOrNull { it.matches(run) }
    Menu(model?.label ?: run?.model ?: "Model", "Model", enabled && models.isNotEmpty()) { close ->
        for ((provider, offered) in models.groupBy { it.provider }) {
            Text(provider, style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.primary,
                modifier = Modifier.padding(horizontal = 12.dp, vertical = 6.dp))
            for (option in offered) {
                Choice(option.label, option == model) { close(); choose(select(option, run, effortOf(run, model))) }
            }
        }
    }
}

@Composable
private fun EffortMenu(model: Model, run: Selection?, enabled: Boolean, choose: (Selection) -> Unit) {
    val current = effortOf(run, model)
    Menu(current?.let { model.effort?.summary(it) } ?: "Effort", "Effort", enabled) { close ->
        for (value in model.effort?.values.orEmpty()) {
            Choice(effortLabel(value), value == current) { close(); choose(select(model, run, value)) }
        }
    }
}

@Composable
private fun Menu(current: String, label: String, enabled: Boolean, items: @Composable (close: () -> Unit) -> Unit) {
    var open by remember { mutableStateOf(false) }
    Box {
        TextButton(onClick = { open = true }, enabled = enabled) {
            Text(current, maxLines = 1, overflow = TextOverflow.Ellipsis, style = MaterialTheme.typography.labelLarge,
                modifier = Modifier.weight(1f, fill = false))
            Icon(LhIcons.Down, contentDescription = "$label, change", modifier = Modifier.padding(start = 4.dp).size(14.dp))
        }
        DropdownMenu(expanded = open, onDismissRequest = { open = false }) { items { open = false } }
    }
}

@Composable
private fun Choice(text: String, selected: Boolean, pick: () -> Unit) {
    DropdownMenuItem(text = { Text(text) }, onClick = pick,
        trailingIcon = if (selected) ({ Icon(LhIcons.Check, contentDescription = "Selected", modifier = Modifier.size(16.dp)) }) else null)
}
