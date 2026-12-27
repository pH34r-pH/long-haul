package org.longhaul.android

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.lifecycle.viewmodel.compose.viewModel
import org.longhaul.android.ui.main.DeployViewModel
import org.longhaul.android.ui.main.FlashViewModel
import org.longhaul.android.ui.main.FleetViewModel
import org.longhaul.android.ui.main.LongHaulApp
import org.longhaul.android.ui.main.UpdateViewModel
import org.longhaul.android.ui.main.WorkViewModel
import org.longhaul.android.ui.theme.LongHaulTheme

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        setContent {
            LongHaulTheme {
                LongHaulApp(
                    viewModel<WorkViewModel>(), viewModel<FleetViewModel>(), viewModel<UpdateViewModel>(factory = UpdateViewModel.Factory),
                    viewModel<FlashViewModel>(), viewModel<DeployViewModel>(),
                )
            }
        }
    }
}
