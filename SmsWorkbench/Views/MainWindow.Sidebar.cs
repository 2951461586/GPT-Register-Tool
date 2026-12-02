using System.Windows.Media.Animation;

namespace SmsWorkbench.Views
{
    public partial class MainWindow
    {
        private const double SidebarExpandedWidth = 240;
        private const double SidebarCollapsedWidth = 64;
        private const double SidebarWidthDelta = SidebarExpandedWidth - SidebarCollapsedWidth;
        private const int SidebarAnimDurationMs = 170;
        private const double ConsoleCollapsedHeight = 36;
        private const double ConsoleMinExpandedHeight = 120;
        private const double ConsoleMaxExpandedHeight = 520;
        private double lastExpandedConsoleHeight = 220;
        private int sidebarAnimationGeneration;

        private void OnSidebarToggleRequested(object sender, RoutedEventArgs e)
        {
            SidebarCollapsed = !SidebarCollapsed;
        }

        private void OnConsoleCollapseToggled(object sender, RoutedEventArgs e)
        {
            if (ConsoleRow is null || ConsoleSplitter is null)
            {
                return;
            }

            if (consoleControl.IsCollapsed)
            {
                if (ConsoleRow.ActualHeight >= ConsoleMinExpandedHeight)
                {
                    lastExpandedConsoleHeight = ConsoleRow.ActualHeight;
                }
                ConsoleRow.MinHeight = ConsoleCollapsedHeight;
                ConsoleRow.MaxHeight = ConsoleCollapsedHeight;
                ConsoleRow.Height = new GridLength(ConsoleCollapsedHeight);
                ConsoleSplitter.Visibility = Visibility.Collapsed;
                return;
            }

            ConsoleRow.MinHeight = ConsoleMinExpandedHeight;
            ConsoleRow.MaxHeight = ConsoleMaxExpandedHeight;
            ConsoleRow.Height = new GridLength(lastExpandedConsoleHeight);
            ConsoleSplitter.Visibility = Visibility.Visible;
        }

        private void ApplySidebarCompact(bool compact)
        {
            // Visual state (tooltip, glyph) lives in the Sidebar control's
            // triggers; the window owns the layout column and GPU slide.
            AnimateSidebar(compact);
        }

        /// <summary>
        /// One-shot layout + GPU <see cref="TranslateTransform"/> sidebar transition.
        /// Never mutates <see cref="ColumnDefinition.Width"/> per frame, so the right
        /// workspace (<c>DataGrid</c> and wrapped <c>LogTextBox</c>) runs layout once
        /// instead of re-measuring on every vsync tick.
        /// </summary>
        private void AnimateSidebar(bool collapse)
        {
            if (SidebarColumn is null)
            {
                return;
            }

            double targetWidth = collapse ? SidebarCollapsedWidth : SidebarExpandedWidth;
            double currentVisualLeft = SidebarColumn.Width.Value + (WorkspaceSlide?.X ?? 0.0);

            StopSidebarAnimation();

            bool canAnimate = IsLoaded
                && SystemParameters.ClientAreaAnimation
                && SidebarHost is not null
                && SidebarSlide is not null
                && WorkspaceSheet is not null
                && WorkspaceSlide is not null
                && WorkspaceSheet.ActualWidth > 0
                && Math.Abs(currentVisualLeft - targetWidth) >= 0.5;

            if (!canAnimate)
            {
                ApplySidebarFinalLayout(targetWidth);
                return;
            }

            int generation = sidebarAnimationGeneration;

            if (collapse)
            {
                // One-shot expand of the right workspace to its final width, then
                // glide it smoothly from its previous visual left edge down to 64px.
                SidebarColumn.Width = new GridLength(SidebarCollapsedWidth);
                ResetSidebarHostSlot();

                double startOffset = Math.Clamp(currentVisualLeft - SidebarCollapsedWidth, 0.0, SidebarWidthDelta);
                ScheduleSidebarSlide(
                    generation,
                    workspaceFrom: startOffset,
                    workspaceTo: 0.0,
                    sidebarFrom: -10.0,
                    sidebarTo: 0.0,
                    finalWidth: SidebarCollapsedWidth);
                return;
            }

            // Expand (64 -> 240): keep Column 0 at 64px during the glide so the
            // right workspace stays at its wider width (zero right-edge gap and
            // zero per-frame re-layout), while the full-width 240px sidebar slides
            // in locked edge-to-edge with the workspace sheet.
            SidebarColumn.Width = new GridLength(SidebarCollapsedWidth);
            Grid.SetColumnSpan(SidebarHost!, 2);
            SidebarHost!.HorizontalAlignment = HorizontalAlignment.Left;
            SidebarHost.Width = SidebarExpandedWidth;

            double workspaceStartX = Math.Clamp(currentVisualLeft - SidebarCollapsedWidth, 0.0, SidebarWidthDelta);
            double sidebarStartX = workspaceStartX - SidebarWidthDelta;
            ScheduleSidebarSlide(
                generation,
                workspaceFrom: workspaceStartX,
                workspaceTo: SidebarWidthDelta,
                sidebarFrom: sidebarStartX,
                sidebarTo: 0.0,
                finalWidth: SidebarExpandedWidth);
        }

        private void ScheduleSidebarSlide(
            int generation,
            double workspaceFrom,
            double workspaceTo,
            double sidebarFrom,
            double sidebarTo,
            double finalWidth)
        {
            // Hold the visual start state synchronously and flush the one-shot
            // layout BEFORE starting the animation clock, so Measure/Arrange never
            // steals Frame 0 from the 170ms slide. Avoid BitmapCache and container
            // Opacity fades: both allocate offscreen D3D9 render targets on Frame 0,
            // whereas pure retained-mode TranslateTransform draws in ~1.5ms.
            WorkspaceSlide!.X = workspaceFrom;
            SidebarSlide!.X = sidebarFrom;
            UpdateLayout();

            _ = Dispatcher.BeginInvoke(DispatcherPriority.Loaded, new Action(() =>
            {
                if (generation != sidebarAnimationGeneration)
                {
                    return;
                }

                var duration = TimeSpan.FromMilliseconds(SidebarAnimDurationMs);
                var ease = new CubicEase { EasingMode = EasingMode.EaseOut };

                var workspaceAnim = new DoubleAnimation(workspaceFrom, workspaceTo, duration)
                {
                    EasingFunction = ease,
                };
                var sidebarSlideAnim = new DoubleAnimation(sidebarFrom, sidebarTo, duration)
                {
                    EasingFunction = ease,
                };

                workspaceAnim.Completed += (_, _) =>
                {
                    if (generation != sidebarAnimationGeneration)
                    {
                        return;
                    }
                    ApplySidebarFinalLayout(finalWidth);
                };

                WorkspaceSlide.BeginAnimation(TranslateTransform.XProperty, workspaceAnim);
                SidebarSlide.BeginAnimation(TranslateTransform.XProperty, sidebarSlideAnim);
            }));
        }

        private void ApplySidebarFinalLayout(double width)
        {
            if (SidebarColumn is not null)
            {
                SidebarColumn.Width = new GridLength(width);
            }
            ResetSidebarHostSlot();
            if (WorkspaceSlide is not null)
            {
                WorkspaceSlide.BeginAnimation(TranslateTransform.XProperty, null);
                WorkspaceSlide.X = 0;
            }
            if (SidebarSlide is not null)
            {
                SidebarSlide.BeginAnimation(TranslateTransform.XProperty, null);
                SidebarSlide.X = 0;
            }
        }

        private void ResetSidebarHostSlot()
        {
            if (SidebarHost is null)
            {
                return;
            }
            Grid.SetColumnSpan(SidebarHost, 1);
            SidebarHost.HorizontalAlignment = HorizontalAlignment.Stretch;
            SidebarHost.Width = double.NaN;
        }

        private void StopSidebarAnimation()
        {
            sidebarAnimationGeneration++;
            if (WorkspaceSlide is not null)
            {
                double currentX = WorkspaceSlide.X;
                WorkspaceSlide.BeginAnimation(TranslateTransform.XProperty, null);
                WorkspaceSlide.X = currentX;
            }
            if (SidebarSlide is not null)
            {
                double currentX = SidebarSlide.X;
                SidebarSlide.BeginAnimation(TranslateTransform.XProperty, null);
                SidebarSlide.X = currentX;
            }
        }
    }
}
