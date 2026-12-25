package org.longhaul.android.ui.main

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import org.longhaul.android.BuildConfig
import org.longhaul.android.data.ReleaseReceipt
import org.longhaul.android.ui.theme.Space

/** The full update control on the This phone tab: what is installed, what is happening, and every action. */
@Composable
internal fun UpdateCard(updates: UpdateViewModel, busy: () -> Boolean) {
    val state = updates.state
    Panel {
        MetaText("App update")
        Text("Installed ${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})", style = MaterialTheme.typography.titleMedium)
        UpdateDetail(state)
        state.release?.let {
            // Not a MetaText: the checksum keeps the case it has in the release record.
            Text(receiptLine(it), style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.padding(vertical = Space.tight))
        }
        UpdateProgress(updates)
        UpdateActions(updates, busy, canCheck = true)
    }
}

/** Appears above Work and Fleet only when an update is available or in progress, and can be put off. */
@Composable
internal fun UpdateNotice(updates: UpdateViewModel, busy: () -> Boolean) {
    Column(Modifier.padding(horizontal = Space.block, vertical = Space.base)) {
        Panel(edge = MaterialTheme.colorScheme.primary) {
            MetaText("App update", color = MaterialTheme.colorScheme.primary)
            UpdateDetail(updates.state)
            UpdateProgress(updates)
            UpdateActions(updates, busy, canCheck = false)
        }
    }
}

@Composable
private fun UpdateDetail(state: UpdateState) {
    val colors = MaterialTheme.colorScheme
    Text(updateDetail(state), style = MaterialTheme.typography.bodyMedium,
        color = if (state is UpdateState.Failed) colors.error else colors.onSurfaceVariant,
        modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite })
}

internal fun updateDetail(state: UpdateState): String = when (state) {
    UpdateState.Idle -> "Updates come from your Fleet host over the tailnet, and only if signed by the same key as this build."
    UpdateState.Checking -> "Checking Fleet…"
    UpdateState.Current -> "You have the latest build."
    is UpdateState.Available -> "Version ${state.release.versionName} is ready (${megabytes(state.release.sizeBytes)} MB)."
    is UpdateState.Downloading -> "Downloading and verifying version ${state.release.versionName}…"
    is UpdateState.Installing -> "Handed to Android to install. The app will restart."
    is UpdateState.Confirming -> "Android needs you to confirm the update."
    is UpdateState.NeedsPermission -> "Allow Long Haul to install apps in Android settings, then come back and tap Update."
    is UpdateState.Busy -> "Finish what you’re sending first, then update."
    UpdateState.Installed -> "Update installed."
    is UpdateState.Failed -> state.message
}

/** Enough of the receipt to compare with the release record. */
private fun receiptLine(release: ReleaseReceipt) = "Build ${release.versionCode} · SHA-256 ${release.sha256.take(12)}"

private fun megabytes(bytes: Long) = String.format(java.util.Locale.ROOT, "%.1f", bytes / 1_048_576.0)

@Composable
private fun UpdateProgress(updates: UpdateViewModel) {
    val release = (updates.state as? UpdateState.Downloading)?.release ?: return
    LinearProgressIndicator(
        progress = { (updates.downloaded.toFloat() / release.sizeBytes).coerceIn(0f, 1f) },
        modifier = Modifier.fillMaxWidth().padding(vertical = Space.tight), strokeCap = StrokeCap.Butt,
        trackColor = MaterialTheme.colorScheme.surfaceContainerHigh, drawStopIndicator = {},
    )
    MetaText("${megabytes(updates.downloaded)} of ${megabytes(release.sizeBytes)} MB")
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun UpdateActions(updates: UpdateViewModel, busy: () -> Boolean, canCheck: Boolean) {
    val context = LocalContext.current
    val state = updates.state
    val release = state.release
    FlowRow(horizontalArrangement = Gap, verticalArrangement = Arrangement.spacedBy(Space.tight), modifier = Modifier.padding(top = Space.tight)) {
        if (state is UpdateState.NeedsPermission) {
            PrimaryButton(onClick = { context.startActivity(updates.permissionIntent()) }) { Text("Open Android settings") }
        }
        if (state is UpdateState.Confirming) PrimaryButton(onClick = updates::confirm) { Text("Confirm") }
        if (state.inFlight) {
            SecondaryButton(onClick = updates::cancel) { Text("Cancel") }
        } else {
            if (release != null) {
                val label = if (state is UpdateState.Failed) "Try again" else "Update"
                if (state is UpdateState.NeedsPermission) SecondaryButton(onClick = { updates.install(release, busy) }) { Text(label) }
                else PrimaryButton(onClick = { updates.install(release, busy) }) { Text(label) }
            }
            if (canCheck) QuietButton(onClick = updates::check) { Text("Check for updates") }
            else QuietButton(onClick = updates::dismiss) { Text("Later") }
        }
    }
}
