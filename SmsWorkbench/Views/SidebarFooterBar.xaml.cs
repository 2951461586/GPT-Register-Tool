using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Shapes;
using SmsWorkbench.Localization;

namespace SmsWorkbench.Views
{
    /// <summary>
    /// Sticky utility footer rendered at the bottom of <see cref="Sidebar"/>,
    /// hosting the tweakcn-inspired Appearance Popover (theme polarity, 6 built-in
    /// presets + active custom card, quick accent swatches &amp; hex override, corner &amp;
    /// UI density with sliding active pills, live WCAG AA contrast badge, and two-way
    /// tweakcn CSS import/export).
    /// </summary>
    public partial class SidebarFooterBar : UserControl
    {
        private readonly Popup appearancePopup;
        private readonly UniformGrid presetGrid;
        private readonly Button customPresetButton;
        private readonly StackPanel accentSwatchRow;
        private readonly TextBox accentHexBox;
        private readonly Grid modeTrack;
        private readonly Border modeActivePill;
        private readonly Button modeSystemBtn;
        private readonly Button modeLightBtn;
        private readonly Button modeDarkBtn;
        private readonly Grid radiusTrack;
        private readonly Border radiusActivePill;
        private readonly Button radiusSharpBtn;
        private readonly Button radiusDefaultBtn;
        private readonly Button radiusSoftBtn;
        private readonly Grid densityTrack;
        private readonly Border densityActivePill;
        private readonly Button densityComfortBtn;
        private readonly Button densityCompactBtn;
        private readonly Border contrastBadge;
        private readonly TextBlock contrastBadgeText;
        private readonly TextBox tweakCnCssBox;
        private readonly Button exportTweakCnCssBtn;
        private readonly TextBlock importStatusText;

        public SidebarFooterBar()
        {
            InitializeComponent();
            appearancePopup = (Popup)FindName("AppearancePopup")!;
            presetGrid = (UniformGrid)FindName("PresetGrid")!;
            customPresetButton = (Button)FindName("CustomPresetButton")!;
            accentSwatchRow = (StackPanel)FindName("AccentSwatchRow")!;
            accentHexBox = (TextBox)FindName("AccentHexBox")!;
            modeTrack = (Grid)FindName("ModeTrack")!;
            modeActivePill = (Border)FindName("ModeActivePill")!;
            modeSystemBtn = (Button)FindName("ModeSystemBtn")!;
            modeLightBtn = (Button)FindName("ModeLightBtn")!;
            modeDarkBtn = (Button)FindName("ModeDarkBtn")!;
            radiusTrack = (Grid)FindName("RadiusTrack")!;
            radiusActivePill = (Border)FindName("RadiusActivePill")!;
            radiusSharpBtn = (Button)FindName("RadiusSharpBtn")!;
            radiusDefaultBtn = (Button)FindName("RadiusDefaultBtn")!;
            radiusSoftBtn = (Button)FindName("RadiusSoftBtn")!;
            densityTrack = (Grid)FindName("DensityTrack")!;
            densityActivePill = (Border)FindName("DensityActivePill")!;
            densityComfortBtn = (Button)FindName("DensityComfortBtn")!;
            densityCompactBtn = (Button)FindName("DensityCompactBtn")!;
            contrastBadge = (Border)FindName("ContrastBadge")!;
            contrastBadgeText = (TextBlock)FindName("ContrastBadgeText")!;
            tweakCnCssBox = (TextBox)FindName("TweakCnCssBox")!;
            exportTweakCnCssBtn = (Button)FindName("ExportTweakCnCssBtn")!;
            importStatusText = (TextBlock)FindName("ImportStatusText")!;
        }

        private MainWindow? HostWindow => Window.GetWindow(this) as MainWindow ?? DataContext as MainWindow;

        private void ThemeDockButton_Click(object sender, RoutedEventArgs e)
        {
            appearancePopup.IsOpen = !appearancePopup.IsOpen;
        }

        private void ThemeDockButton_RightClick(object sender, MouseButtonEventArgs e)
        {
            e.Handled = true;
            appearancePopup.IsOpen = false;
            HostWindow?.NavCommand.Execute("theme");
        }

        private void AppearancePopup_Opened(object? sender, EventArgs e)
        {
            RefreshPopoverState(animatePills: false);
            Dispatcher.BeginInvoke(
                new Action(() => UpdateAllSegmentPills(animate: false)),
                DispatcherPriority.Loaded);
        }

        private void SegmentTrack_SizeChanged(object sender, SizeChangedEventArgs e)
        {
            UpdateAllSegmentPills(animate: false);
        }

        private void ModeSystem_Click(object sender, RoutedEventArgs e) => ApplyMode(DesktopThemeMode.System);

        private void ModeLight_Click(object sender, RoutedEventArgs e) => ApplyMode(DesktopThemeMode.Light);

        private void ModeDark_Click(object sender, RoutedEventArgs e) => ApplyMode(DesktopThemeMode.Dark);

        private void RadiusSharp_Click(object sender, RoutedEventArgs e) => ApplyCornerDensity(CornerDensity.Sharp);

        private void RadiusDefault_Click(object sender, RoutedEventArgs e) => ApplyCornerDensity(CornerDensity.Default);

        private void RadiusSoft_Click(object sender, RoutedEventArgs e) => ApplyCornerDensity(CornerDensity.Soft);

        private void DensityComfort_Click(object sender, RoutedEventArgs e) => ApplyUiDensity(UiDensity.Comfortable);

        private void DensityCompact_Click(object sender, RoutedEventArgs e) => ApplyUiDensity(UiDensity.Compact);

        private void ApplyMode(DesktopThemeMode mode)
        {
            HostWindow?.SetThemeMode(mode);
            RefreshPopoverState(animatePills: true);
        }

        private void ApplyCornerDensity(CornerDensity density)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;
            win.SetAppearance(win.CurrentAppearance with { CornerDensity = density });
            RefreshPopoverState(animatePills: true);
        }

        private void ApplyUiDensity(UiDensity density)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;
            win.SetAppearance(win.CurrentAppearance with { UiDensity = density });
            RefreshPopoverState(animatePills: true);
        }

        private void SelectPreset(ThemePresetDefinition preset)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;
            win.SetAppearance(win.CurrentAppearance with { PresetId = preset.Id, AccentOverrideHex = "" });
            importStatusText.Visibility = Visibility.Collapsed;
            RefreshPopoverState(animatePills: false);
        }

        private void SelectCustomPreset_Click(object sender, RoutedEventArgs e)
        {
            MainWindow? win = HostWindow;
            if (win is null || string.IsNullOrWhiteSpace(win.CurrentAppearance.CustomTweakCnCss)) return;
            win.SetAppearance(win.CurrentAppearance with { PresetId = ThemePresetEngine.CustomPresetId });
            RefreshPopoverState(animatePills: false);
        }

        private void ApplyAccentHex(string hex)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;
            string cleaned = (hex ?? string.Empty).Trim();
            if (cleaned.Length == 0)
            {
                win.SetAppearance(win.CurrentAppearance with { AccentOverrideHex = "" });
                RefreshPopoverState(animatePills: false);
                return;
            }
            if (!ThemePresetEngine.TryParseCssColor(cleaned, out RgbColor parsed))
            {
                ShowImportMessage(Loc.T("强调色格式无效，请输入如 #2563EB"), isError: true);
                return;
            }
            win.SetAppearance(win.CurrentAppearance with { AccentOverrideHex = parsed.ToHex() });
            importStatusText.Visibility = Visibility.Collapsed;
            RefreshPopoverState(animatePills: false);
        }

        private void AccentHexBox_KeyDown(object sender, KeyEventArgs e)
        {
            if (e.Key != Key.Enter) return;
            e.Handled = true;
            ApplyAccentHex(accentHexBox.Text);
        }

        private void AccentHexBox_LostFocus(object sender, RoutedEventArgs e)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;
            string current = (win.CurrentAppearance.AccentOverrideHex ?? string.Empty).Trim();
            string typed = (accentHexBox.Text ?? string.Empty).Trim();
            if (!string.Equals(current, typed, StringComparison.OrdinalIgnoreCase))
            {
                ApplyAccentHex(typed);
            }
        }

        private void ApplyTweakCnCss_Click(object sender, RoutedEventArgs e)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;

            string css = tweakCnCssBox.Text ?? string.Empty;
            TweakCnParseResult parsed = ThemePresetEngine.TryParseTweakCnCss(css);
            if (!parsed.Ok || parsed.Preset is null)
            {
                ShowImportMessage(parsed.ErrorMessage, isError: true);
                return;
            }

            DesktopAppearancePreferences next = win.CurrentAppearance with
            {
                PresetId = ThemePresetEngine.CustomPresetId,
                CornerDensity = parsed.SuggestedCornerDensity ?? win.CurrentAppearance.CornerDensity,
                CustomTweakCnCss = css,
                AccentOverrideHex = "",
            };
            win.SetAppearance(next);
            ShowImportMessage(Loc.T("已应用 tweakcn 自定义主题"), isError: false);
            RefreshPopoverState(animatePills: true);
        }

        private void ExportTweakCnCss_Click(object sender, RoutedEventArgs e)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;

            DesktopAppearancePreferences pref = win.CurrentAppearance;
            ThemePresetDefinition resolved = ThemePresetEngine.ResolvePreset(pref.PresetId, pref.CustomTweakCnCss);
            ThemePresetDefinition effective = ThemePresetEngine.ApplyAccentOverride(resolved, pref.AccentOverrideHex);
            string css = ThemePresetEngine.ExportTweakCnCss(effective, pref.CornerDensity);
            tweakCnCssBox.Text = css;

            try
            {
                Clipboard.SetText(css);
                MotionBehaviors.TriggerCopyFeedback(exportTweakCnCssBtn);
                ShowImportMessage(Loc.T("已复制当前 tweakcn CSS 变量到剪贴板"), isError: false);
            }
            catch (Exception ex)
            {
                ShowImportMessage(Loc.T("复制 CSS 失败：") + ex.Message, isError: true);
            }
        }

        private void ResetAppearance_Click(object sender, RoutedEventArgs e)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;

            tweakCnCssBox.Text = string.Empty;
            accentHexBox.Text = string.Empty;
            win.SetAppearance(new DesktopAppearancePreferences());
            ShowImportMessage(Loc.T("已恢复默认外观"), isError: false);
            RefreshPopoverState(animatePills: true);
        }

        private void ShowImportMessage(string message, bool isError)
        {
            importStatusText.Text = message;
            importStatusText.SetResourceReference(
                TextBlock.ForegroundProperty,
                isError ? "Danger" : "Success");
            importStatusText.Visibility = Visibility.Visible;
        }

        private void RefreshPopoverState(bool animatePills)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;

            DesktopThemeMode mode = win.CurrentThemeMode;
            DesktopAppearancePreferences pref = win.CurrentAppearance;
            bool isDark = win.IsDarkThemeActive;

            modeSystemBtn.Tag = mode == DesktopThemeMode.System ? "active" : null;
            modeLightBtn.Tag = mode == DesktopThemeMode.Light ? "active" : null;
            modeDarkBtn.Tag = mode == DesktopThemeMode.Dark ? "active" : null;

            radiusSharpBtn.Tag = pref.CornerDensity == CornerDensity.Sharp ? "active" : null;
            radiusDefaultBtn.Tag = pref.CornerDensity == CornerDensity.Default ? "active" : null;
            radiusSoftBtn.Tag = pref.CornerDensity == CornerDensity.Soft ? "active" : null;

            densityComfortBtn.Tag = pref.UiDensity == UiDensity.Comfortable ? "active" : null;
            densityCompactBtn.Tag = pref.UiDensity == UiDensity.Compact ? "active" : null;

            if (string.IsNullOrEmpty(tweakCnCssBox.Text) && !string.IsNullOrWhiteSpace(pref.CustomTweakCnCss))
            {
                tweakCnCssBox.Text = pref.CustomTweakCnCss;
            }
            if (!accentHexBox.IsKeyboardFocused)
            {
                accentHexBox.Text = pref.AccentOverrideHex ?? string.Empty;
            }

            RebuildPresetCards(pref, isDark);
            RebuildAccentSwatches(pref.AccentOverrideHex);
            UpdateAllSegmentPills(animate: animatePills);

            ThemePresetDefinition activePreset = ThemePresetEngine.ApplyAccentOverride(
                ThemePresetEngine.ResolvePreset(pref.PresetId, pref.CustomTweakCnCss),
                pref.AccentOverrideHex);
            Dictionary<string, RgbColor> colorMap = ThemePresetEngine.BuildColorMap(
                isDark ? activePreset.Dark : activePreset.Light,
                isDark);
            ThemeContrastReport report = ThemePresetEngine.EvaluateContrast(colorMap);
            contrastBadge.Tag = report.PassesAa ? "success" : "warn";
            contrastBadgeText.Text = report.PassesAa
                ? Loc.F("对比度 AA {0:F1}:1", report.MinimumTextContrast)
                : Loc.F("对比度偏低 {0:F1}:1", report.MinimumTextContrast);
        }

        private void UpdateAllSegmentPills(bool animate)
        {
            MainWindow? win = HostWindow;
            if (win is null) return;

            Button activeMode = win.CurrentThemeMode switch
            {
                DesktopThemeMode.Light => modeLightBtn,
                DesktopThemeMode.Dark => modeDarkBtn,
                _ => modeSystemBtn,
            };
            MotionBehaviors.AnimateSlidingPill(modeActivePill, activeMode, modeTrack, animate);

            Button activeRadius = win.CurrentAppearance.CornerDensity switch
            {
                CornerDensity.Sharp => radiusSharpBtn,
                CornerDensity.Soft => radiusSoftBtn,
                _ => radiusDefaultBtn,
            };
            MotionBehaviors.AnimateSlidingPill(radiusActivePill, activeRadius, radiusTrack, animate);

            Button activeDensity = win.CurrentAppearance.UiDensity == UiDensity.Compact
                ? densityCompactBtn
                : densityComfortBtn;
            MotionBehaviors.AnimateSlidingPill(densityActivePill, activeDensity, densityTrack, animate);
        }

        private void RebuildPresetCards(DesktopAppearancePreferences pref, bool isDark)
        {
            presetGrid.Children.Clear();
            foreach (ThemePresetDefinition preset in ThemePresetEngine.BuiltInPresets)
            {
                bool isSelected = string.Equals(preset.Id, pref.PresetId, StringComparison.OrdinalIgnoreCase);
                ThemeSchemeSeed seed = isDark ? preset.Dark : preset.Light;
                presetGrid.Children.Add(BuildPresetCard(preset, seed, isSelected));
            }

            bool hasCustom = !string.IsNullOrWhiteSpace(pref.CustomTweakCnCss);
            if (!hasCustom)
            {
                customPresetButton.Visibility = Visibility.Collapsed;
                return;
            }

            TweakCnParseResult parsed = ThemePresetEngine.TryParseTweakCnCss(pref.CustomTweakCnCss);
            if (!parsed.Ok || parsed.Preset is null)
            {
                customPresetButton.Visibility = Visibility.Collapsed;
                return;
            }

            bool customSelected = string.Equals(pref.PresetId, ThemePresetEngine.CustomPresetId, StringComparison.OrdinalIgnoreCase);
            ThemeSchemeSeed customSeed = isDark ? parsed.Preset.Dark : parsed.Preset.Light;

            var row = new DockPanel { LastChildFill = true };
            var dots = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            AddDot(dots, customSeed.SurfacePage);
            AddDot(dots, customSeed.SurfaceCard);
            AddDot(dots, customSeed.Primary);
            AddDot(dots, customSeed.TextMain);
            DockPanel.SetDock(dots, Dock.Right);
            row.Children.Add(dots);

            var label = new TextBlock
            {
                Text = Loc.T(parsed.Preset.NameKey),
                FontWeight = customSelected ? FontWeights.SemiBold : FontWeights.Medium,
                VerticalAlignment = VerticalAlignment.Center,
                TextTrimming = TextTrimming.CharacterEllipsis,
            };
            label.SetResourceReference(TextBlock.FontSizeProperty, "Type.Caption.Size");
            label.SetResourceReference(TextBlock.ForegroundProperty, "TextMain");
            row.Children.Add(label);

            customPresetButton.Content = row;
            customPresetButton.ToolTip = Loc.T(parsed.Preset.TaglineKey);
            customPresetButton.SetResourceReference(Control.BackgroundProperty, customSelected ? "PrimarySoft" : "Surface.Block");
            customPresetButton.SetResourceReference(Control.BorderBrushProperty, customSelected ? "AccentIndicator" : "Divider");
            customPresetButton.Visibility = Visibility.Visible;
        }

        private Button BuildPresetCard(ThemePresetDefinition preset, ThemeSchemeSeed seed, bool isSelected)
        {
            var swatchRow = new StackPanel
            {
                Orientation = Orientation.Horizontal,
                Margin = new Thickness(0, 0, 0, 5),
            };
            AddDot(swatchRow, seed.SurfacePage);
            AddDot(swatchRow, seed.SurfaceCard);
            AddDot(swatchRow, seed.Primary);
            AddDot(swatchRow, seed.TextMain);

            var title = new TextBlock
            {
                Text = Loc.T(preset.NameKey),
                FontWeight = isSelected ? FontWeights.SemiBold : FontWeights.Medium,
                TextTrimming = TextTrimming.CharacterEllipsis,
            };
            title.SetResourceReference(TextBlock.FontSizeProperty, "Type.Caption.Size");
            title.SetResourceReference(TextBlock.ForegroundProperty, "TextMain");

            var body = new StackPanel();
            body.Children.Add(swatchRow);
            body.Children.Add(title);

            var cardButton = new Button
            {
                Margin = new Thickness(0, 0, 6, 6),
                Padding = new Thickness(8, 7, 8, 7),
                Height = double.NaN,
                HorizontalContentAlignment = HorizontalAlignment.Stretch,
                ToolTip = Loc.T(preset.TaglineKey),
                Content = body,
            };
            cardButton.SetResourceReference(Control.BackgroundProperty, isSelected ? "PrimarySoft" : "Surface.Block");
            cardButton.SetResourceReference(Control.BorderBrushProperty, isSelected ? "AccentIndicator" : "Divider");
            cardButton.Click += (_, _) => SelectPreset(preset);
            return cardButton;
        }

        private void RebuildAccentSwatches(string? activeHex)
        {
            accentSwatchRow.Children.Clear();
            string normalizedActive = (activeHex ?? string.Empty).Trim();

            // First dot clears any custom accent override back to the active preset's primary.
            var resetBtn = BuildSwatchDotButton(
                rgb: null,
                tooltip: Loc.T("跟随预设主色"),
                isSelected: normalizedActive.Length == 0,
                onClick: () => ApplyAccentHex(""));
            accentSwatchRow.Children.Add(resetBtn);

            foreach ((string labelKey, string hex) in ThemePresetEngine.QuickAccentSwatches)
            {
                RgbColor rgb = RgbColor.FromHex(hex);
                bool selected = string.Equals(normalizedActive, hex, StringComparison.OrdinalIgnoreCase);
                accentSwatchRow.Children.Add(BuildSwatchDotButton(
                    rgb: rgb,
                    tooltip: $"{Loc.T(labelKey)} ({hex})",
                    isSelected: selected,
                    onClick: () => ApplyAccentHex(hex)));
            }
        }

        private static Button BuildSwatchDotButton(RgbColor? rgb, string tooltip, bool isSelected, Action onClick)
        {
            UIElement glyph;
            if (rgb.HasValue)
            {
                var fill = new SolidColorBrush(Color.FromArgb(rgb.Value.A, rgb.Value.R, rgb.Value.G, rgb.Value.B));
                fill.Freeze();
                glyph = new Ellipse
                {
                    Width = 14,
                    Height = 14,
                    Fill = fill,
                    HorizontalAlignment = HorizontalAlignment.Center,
                    VerticalAlignment = VerticalAlignment.Center,
                };
            }
            else
            {
                var dot = new Ellipse
                {
                    Width = 14,
                    Height = 14,
                    StrokeThickness = 1.5,
                    StrokeDashArray = new DoubleCollection { 2, 1.5 },
                    HorizontalAlignment = HorizontalAlignment.Center,
                    VerticalAlignment = VerticalAlignment.Center,
                };
                dot.SetResourceReference(Shape.StrokeProperty, "TextMuted");
                glyph = dot;
            }

            var btn = new Button
            {
                Width = 22,
                Height = 22,
                Padding = new Thickness(0),
                Margin = new Thickness(0, 0, 4, 0),
                ToolTip = tooltip,
                Cursor = Cursors.Hand,
                Content = glyph,
            };
            btn.SetResourceReference(Control.BackgroundProperty, isSelected ? "PrimarySoft" : "Transparent");
            btn.SetResourceReference(Control.BorderBrushProperty, isSelected ? "AccentIndicator" : "Divider");
            btn.Click += (_, _) => onClick();
            return btn;
        }

        private static void AddDot(StackPanel row, RgbColor rgb)
        {
            var brush = new SolidColorBrush(Color.FromArgb(rgb.A, rgb.R, rgb.G, rgb.B));
            brush.Freeze();
            var dot = new Ellipse
            {
                Width = 10,
                Height = 10,
                Margin = new Thickness(0, 0, 4, 0),
                Fill = brush,
                StrokeThickness = 0.75,
            };
            dot.SetResourceReference(Shape.StrokeProperty, "WorkspaceFrameOutline");
            row.Children.Add(dot);
        }
    }
}
