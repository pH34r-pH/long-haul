package org.longhaul.android.ui.main

import android.os.Build
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import java.util.Locale
import org.longhaul.android.data.Vessel
import org.longhaul.android.data.thisPhone
import org.longhaul.android.ui.theme.Space

@Composable
internal fun PhoneScreen(updates: UpdateViewModel, busy: () -> Boolean, flash: FlashViewModel) {
    val context = LocalContext.current
    val hardware = remember { thisPhone(context) }
    Page("This phone", "${Build.MANUFACTURER.replaceFirstChar { it.titlecase(Locale.ROOT) }} ${Build.MODEL} · Android ${Build.VERSION.RELEASE}") {
        ContributeCard(flash)
        UpdateCard(updates, busy)
        HardwareCard(hardware)
    }
}

@Composable
private fun HardwareCard(phone: Vessel) {
    Panel {
        Text("Hardware", style = MaterialTheme.typography.titleMedium)
        ResourceList(phone)
    }
}

@Composable
internal fun Page(title: String, subtitle: String, content: @Composable () -> Unit) {
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = Space.block),
        verticalArrangement = Arrangement.spacedBy(Space.inner)) {
        Column(Modifier.padding(top = Space.section, bottom = Space.tight), verticalArrangement = Arrangement.spacedBy(Space.tight)) {
            Text(title, style = MaterialTheme.typography.headlineMedium)
            MetaText(subtitle)
        }
        Rail()
        content()
        Spacer(Modifier.height(Space.tight))
    }
}

@Composable
internal fun InfoCard(title: String, detail: String) {
    Panel {
        Text(title, style = MaterialTheme.typography.titleMedium)
        Text(detail, style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
    }
}

@Composable
private fun ContributeCard(flash: FlashViewModel) {
    val detail = when {
        !flash.configured -> "Set the Fleet address on the Fleet tab first."
        !flash.enrolled -> "Enroll this phone so Fleet can list it and count verified work."
        flash.contributing -> "Running a small synthetic job every few seconds while the app is open. ${flash.accepted} accepted so far."
        else -> "Runs a small synthetic job (a CPU toy test, not NPU or GPU yet) while the app is open. The gateway checks each result."
    }
    Panel {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(Space.inner)) {
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(Space.tight)) {
                Text("Contribute compute", style = MaterialTheme.typography.titleMedium)
                Text(detail, style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            val usable = flash.configured && flash.enrolled
            Switch(checked = flash.contributing, onCheckedChange = flash::toggleContributing, enabled = usable,
                modifier = Modifier.semantics { contentDescription = "Contribute compute" })
        }
        flash.message?.let { Text(it, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant) }
        if (flash.configured && !flash.enrolled) {
            PrimaryButton(onClick = flash::enroll, enabled = !flash.busy) { Text(if (flash.busy) "Enrolling…" else "Enroll this phone") }
        }
    }
}
