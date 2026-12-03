package org.longhaul.android.ui.main

import android.os.Build
import org.longhaul.android.BuildConfig
import org.longhaul.android.data.Vessel
import org.longhaul.android.data.thisPhone
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import java.util.Locale

@Composable
internal fun PhoneScreen(updates: UpdateViewModel, busy: Boolean, flash: FlashViewModel) {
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
    Card(Modifier.fillMaxWidth(), colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceContainer)) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text("Hardware", fontWeight = FontWeight.SemiBold)
            ResourceList(phone)
        }
    }
}

@Composable
internal fun Page(title: String, subtitle: String, content: @Composable () -> Unit) {
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Column(Modifier.padding(start = 4.dp, top = 20.dp, bottom = 4.dp)) {
            Text(title, style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.SemiBold)
            Text(subtitle, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
        content()
    }
}

@Composable
internal fun InfoCard(title: String, detail: String) {
    Card(Modifier.fillMaxWidth(), colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceContainer)) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text(title, fontWeight = FontWeight.SemiBold)
            Text(detail, style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

@Composable
internal fun UpdateCard(updates: UpdateViewModel, busy: Boolean) {
    val context = LocalContext.current
    val state = updates.state
    val detail = when (state) {
        UpdateState.Idle -> "Updates come from your Fleet host over the tailnet, and only if signed by the same key as this build."
        UpdateState.Checking -> "Checking Fleet…"
        UpdateState.Current -> "You have the latest build."
        is UpdateState.Available -> "Version ${state.release.versionName} is ready (${state.release.sizeBytes / 1_048_576} MB)."
        UpdateState.Downloading -> "Downloading and verifying…"
        UpdateState.Installing -> "Handed to Android to install. The app will restart."
        is UpdateState.NeedsPermission -> "Allow Long Haul to install apps in Android settings, then come back and tap Update."
        is UpdateState.Failed -> state.message
    }
    InfoActionCard("Installed ${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})", detail) {
        when (state) {
            is UpdateState.Available -> TextButton(onClick = { updates.install(state.release, busy) }) { Text("Update") }
            is UpdateState.NeedsPermission -> {
                TextButton(onClick = { context.startActivity(updates.permissionIntent()) }) { Text("Open Android settings") }
                TextButton(onClick = { updates.install(state.release, busy) }) { Text("Update") }
            }
            UpdateState.Checking, UpdateState.Downloading, UpdateState.Installing -> Unit
            else -> TextButton(onClick = updates::check) { Text("Check for updates") }
        }
    }
}

@Composable
private fun InfoActionCard(title: String, detail: String, action: @Composable () -> Unit) {
    Card(Modifier.fillMaxWidth(), colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceContainer)) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text(title, fontWeight = FontWeight.SemiBold)
            Text(detail, style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            action()
        }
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
    Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceContainer)) {
        Column(Modifier.fillMaxWidth().padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Text("Contribute compute", fontWeight = FontWeight.SemiBold)
                    Text(detail, style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
                val usable = flash.configured && flash.enrolled
                Switch(checked = flash.contributing, onCheckedChange = flash::toggleContributing, enabled = usable,
                    modifier = Modifier.semantics { contentDescription = "Contribute compute" })
            }
            flash.message?.let { Text(it, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant) }
            if (flash.configured && !flash.enrolled) {
                Button(onClick = flash::enroll, enabled = !flash.busy) { Text(if (flash.busy) "Enrolling…" else "Enroll this phone") }
            }
        }
    }
}
