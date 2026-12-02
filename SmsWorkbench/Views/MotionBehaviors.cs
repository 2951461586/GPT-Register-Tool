using System.Text.RegularExpressions;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Shapes;

namespace SmsWorkbench.Views
{
    /// <summary>
    /// Lightweight, native-WPF micro-interaction attached behaviors inspired by
    /// restrained productivity patterns (CountUp numeric transitions, subtle
    /// pointer-tracking radial spotlight glow, active-only ProgressBar sheen,
    /// sliding segment pill indicator, copy-to-check feedback, and soft panel entrance).
    /// Every animation honours <see cref="SystemParameters.ClientAreaAnimation"/>.
    /// </summary>
    public static class MotionBehaviors
    {
        private const int CountUpDurationMs = 220;
        private static readonly Regex CountUpNumberRegex = new(
            @"^(?<prefix>[^\d-]*)(?<num>-?\d{1,3}(?:,\d{3})*|-?\d+)(?<suffix>.*)$",
            RegexOptions.Compiled);

        // ── Shared button chrome properties (eliminates 4 duplicated templates) ─
        public static readonly DependencyProperty HoverBackgroundProperty =
            DependencyProperty.RegisterAttached(
                "HoverBackground",
                typeof(Brush),
                typeof(MotionBehaviors),
                new PropertyMetadata(Brushes.Transparent));

        public static Brush? GetHoverBackground(DependencyObject obj)
            => (Brush?)obj.GetValue(HoverBackgroundProperty);

        public static void SetHoverBackground(DependencyObject obj, Brush? value)
            => obj.SetValue(HoverBackgroundProperty, value);

        public static readonly DependencyProperty HoverBorderBrushProperty =
            DependencyProperty.RegisterAttached(
                "HoverBorderBrush",
                typeof(Brush),
                typeof(MotionBehaviors),
                new PropertyMetadata(Brushes.Transparent));

        public static Brush? GetHoverBorderBrush(DependencyObject obj)
            => (Brush?)obj.GetValue(HoverBorderBrushProperty);

        public static void SetHoverBorderBrush(DependencyObject obj, Brush? value)
            => obj.SetValue(HoverBorderBrushProperty, value);

        public static readonly DependencyProperty PressedBackgroundProperty =
            DependencyProperty.RegisterAttached(
                "PressedBackground",
                typeof(Brush),
                typeof(MotionBehaviors),
                new PropertyMetadata(Brushes.Transparent));

        public static Brush? GetPressedBackground(DependencyObject obj)
            => (Brush?)obj.GetValue(PressedBackgroundProperty);

        public static void SetPressedBackground(DependencyObject obj, Brush? value)
            => obj.SetValue(PressedBackgroundProperty, value);

        public static readonly DependencyProperty PressedBorderBrushProperty =
            DependencyProperty.RegisterAttached(
                "PressedBorderBrush",
                typeof(Brush),
                typeof(MotionBehaviors),
                new PropertyMetadata(Brushes.Transparent));

        public static Brush? GetPressedBorderBrush(DependencyObject obj)
            => (Brush?)obj.GetValue(PressedBorderBrushProperty);

        public static void SetPressedBorderBrush(DependencyObject obj, Brush? value)
            => obj.SetValue(PressedBorderBrushProperty, value);

        public static readonly DependencyProperty CornerRadiusProperty =
            DependencyProperty.RegisterAttached(
                "CornerRadius",
                typeof(CornerRadius),
                typeof(MotionBehaviors),
                new PropertyMetadata(new CornerRadius(8)));

        public static CornerRadius GetCornerRadius(DependencyObject obj)
            => (CornerRadius)obj.GetValue(CornerRadiusProperty);

        public static void SetCornerRadius(DependencyObject obj, CornerRadius value)
            => obj.SetValue(CornerRadiusProperty, value);

        // ── Placeholder (subtle muted hint for empty TextBoxes) ──────────────
        public static readonly DependencyProperty PlaceholderProperty =
            DependencyProperty.RegisterAttached(
                "Placeholder",
                typeof(string),
                typeof(MotionBehaviors),
                new PropertyMetadata(string.Empty));

        public static string GetPlaceholder(DependencyObject obj)
            => (string)obj.GetValue(PlaceholderProperty);

        public static void SetPlaceholder(DependencyObject obj, string value)
            => obj.SetValue(PlaceholderProperty, value);

        // ── CountUpText (smooth integer roll on KPI TextBlocks) ──────────────
        public static readonly DependencyProperty CountUpTextProperty =
            DependencyProperty.RegisterAttached(
                "CountUpText",
                typeof(string),
                typeof(MotionBehaviors),
                new PropertyMetadata(null, OnCountUpTextChanged));

        private static readonly DependencyProperty CountUpStateProperty =
            DependencyProperty.RegisterAttached(
                "CountUpState",
                typeof(CountUpState),
                typeof(MotionBehaviors),
                new PropertyMetadata(null));

        public static string? GetCountUpText(DependencyObject obj)
            => (string?)obj.GetValue(CountUpTextProperty);

        public static void SetCountUpText(DependencyObject obj, string? value)
            => obj.SetValue(CountUpTextProperty, value);

        private static void OnCountUpTextChanged(DependencyObject d, DependencyPropertyChangedEventArgs e)
        {
            if (d is not TextBlock textBlock) return;
            string nextText = e.NewValue as string ?? string.Empty;

            var state = (CountUpState?)textBlock.GetValue(CountUpStateProperty);
            if (state is null)
            {
                state = new CountUpState(textBlock);
                textBlock.SetValue(CountUpStateProperty, state);
            }

            state.Update(nextText);
        }

        private sealed class CountUpState
        {
            private readonly TextBlock target;
            private bool initialized;
            private long displayedValue;
            private long startValue;
            private long endValue;
            private Stopwatch? stopwatch;
            private EventHandler? renderingHandler;

            public CountUpState(TextBlock target)
            {
                this.target = target;
                target.Unloaded += (_, _) => Stop();
            }

            public void Update(string nextText)
            {
                Match match = CountUpNumberRegex.Match(nextText);
                if (!match.Success
                    || !long.TryParse(
                        match.Groups["num"].Value,
                        NumberStyles.Integer | NumberStyles.AllowThousands,
                        CultureInfo.InvariantCulture,
                        out long parsed))
                {
                    Stop();
                    initialized = false;
                    target.Text = nextText;
                    return;
                }

                string prefix = match.Groups["prefix"].Value;
                string suffix = match.Groups["suffix"].Value;
                bool useThousands = match.Groups["num"].Value.Contains(',', StringComparison.Ordinal);

                if (!initialized || !target.IsLoaded || !SystemParameters.ClientAreaAnimation || displayedValue == parsed)
                {
                    Stop();
                    initialized = true;
                    displayedValue = parsed;
                    target.Text = nextText;
                    return;
                }

                startValue = displayedValue;
                endValue = parsed;
                Stop();
                stopwatch = Stopwatch.StartNew();

                EventHandler? handler = null;
                handler = (_, _) =>
                {
                    double elapsed = stopwatch?.Elapsed.TotalMilliseconds ?? CountUpDurationMs;
                    double t = Math.Min(1.0, elapsed / CountUpDurationMs);
                    double inv = 1.0 - t;
                    double eased = 1.0 - inv * inv * inv;
                    long current = t >= 1.0
                        ? endValue
                        : startValue + (long)Math.Round((endValue - startValue) * eased);

                    if (current != displayedValue || t >= 1.0)
                    {
                        displayedValue = current;
                        string formatted = useThousands
                            ? current.ToString("N0", CultureInfo.InvariantCulture)
                            : current.ToString(CultureInfo.InvariantCulture);
                        target.Text = t >= 1.0 ? nextText : prefix + formatted + suffix;
                    }

                    if (t >= 1.0)
                    {
                        Stop();
                    }
                };

                renderingHandler = handler;
                CompositionTarget.Rendering += handler;
            }

            private void Stop()
            {
                if (renderingHandler is not null)
                {
                    CompositionTarget.Rendering -= renderingHandler;
                    renderingHandler = null;
                }
                stopwatch?.Stop();
                stopwatch = null;
            }
        }

        // ── EnableSpotlight (subtle radial hover sheen on cards/tiles) ───────
        public static readonly DependencyProperty EnableSpotlightProperty =
            DependencyProperty.RegisterAttached(
                "EnableSpotlight",
                typeof(bool),
                typeof(MotionBehaviors),
                new PropertyMetadata(false, OnEnableSpotlightChanged));

        private static readonly DependencyProperty SpotlightControllerProperty =
            DependencyProperty.RegisterAttached(
                "SpotlightController",
                typeof(SpotlightController),
                typeof(MotionBehaviors),
                new PropertyMetadata(null));

        public static bool GetEnableSpotlight(DependencyObject obj)
            => (bool)obj.GetValue(EnableSpotlightProperty);

        public static void SetEnableSpotlight(DependencyObject obj, bool value)
            => obj.SetValue(EnableSpotlightProperty, value);

        private static void OnEnableSpotlightChanged(DependencyObject d, DependencyPropertyChangedEventArgs e)
        {
            if (d is not Border overlay) return;

            var existing = (SpotlightController?)overlay.GetValue(SpotlightControllerProperty);
            existing?.Detach();
            overlay.ClearValue(SpotlightControllerProperty);

            if (e.NewValue is true)
            {
                var controller = new SpotlightController(overlay);
                overlay.SetValue(SpotlightControllerProperty, controller);
                controller.Attach();
            }
        }

        private sealed class SpotlightController
        {
            private const double MinPointerDeltaSquared = 9.0; // >= 3px move before updating
            private static readonly long MinUpdateIntervalTicks = Stopwatch.Frequency / 60;

            private readonly Border overlay;
            private FrameworkElement? host;
            private RadialGradientBrush? brush;
            private TranslateTransform? brushOffset;
            private Color? lastAccentColor;
            private Point lastPoint = new(double.NaN, double.NaN);
            private long lastUpdateTimestamp;

            public SpotlightController(Border overlay)
            {
                this.overlay = overlay;
            }

            public void Attach()
            {
                overlay.Loaded += OnLoaded;
                overlay.Unloaded += OnUnloaded;
                if (overlay.IsLoaded)
                {
                    BindHost();
                }
            }

            public void Detach()
            {
                overlay.Loaded -= OnLoaded;
                overlay.Unloaded -= OnUnloaded;
                UnbindHost();
            }

            private void OnLoaded(object sender, RoutedEventArgs e) => BindHost();

            private void OnUnloaded(object sender, RoutedEventArgs e) => UnbindHost();

            private void BindHost()
            {
                UnbindHost();
                host = overlay.TemplatedParent as FrameworkElement
                    ?? VisualTreeHelper.GetParent(overlay) as FrameworkElement
                    ?? overlay;
                if (host is null) return;

                host.MouseEnter += OnMouseEnter;
                host.MouseMove += OnMouseMove;
                host.MouseLeave += OnMouseLeave;
            }

            private void UnbindHost()
            {
                if (host is null) return;
                host.MouseEnter -= OnMouseEnter;
                host.MouseMove -= OnMouseMove;
                host.MouseLeave -= OnMouseLeave;
                host = null;
            }

            private void EnsureBrush()
            {
                Color accent = (overlay.TryFindResource("AccentIndicator") as SolidColorBrush)?.Color
                    ?? Color.FromRgb(124, 58, 237);
                if (brush is not null && brushOffset is not null && lastAccentColor == accent)
                {
                    return;
                }

                lastAccentColor = accent;
                Color glow = Color.FromArgb(0x22, accent.R, accent.G, accent.B);
                Color edge = Color.FromArgb(0x00, accent.R, accent.G, accent.B);

                brushOffset ??= new TranslateTransform();
                var stops = new GradientStopCollection
                {
                    new GradientStop(glow, 0.0),
                    new GradientStop(edge, 1.0),
                };
                stops.Freeze();

                brush = new RadialGradientBrush
                {
                    MappingMode = BrushMappingMode.RelativeToBoundingBox,
                    RadiusX = 0.62,
                    RadiusY = 1.05,
                    Center = new Point(0.5, 0.5),
                    GradientOrigin = new Point(0.5, 0.5),
                    RelativeTransform = brushOffset,
                    GradientStops = stops,
                };
                overlay.Background = brush;
            }

            private void OnMouseEnter(object sender, MouseEventArgs e)
            {
                EnsureBrush();
                lastPoint = new Point(double.NaN, double.NaN);
                lastUpdateTimestamp = 0;
                UpdateOrigin(e, force: true);
                AnimateOpacity(1.0, 90);
            }

            private void OnMouseMove(object sender, MouseEventArgs e)
            {
                if (brush is null || brushOffset is null) EnsureBrush();
                UpdateOrigin(e, force: false);
            }

            private void OnMouseLeave(object sender, MouseEventArgs e)
            {
                AnimateOpacity(0.0, 140);
            }

            private void UpdateOrigin(MouseEventArgs e, bool force)
            {
                if (host is null || brushOffset is null || host.ActualWidth <= 0 || host.ActualHeight <= 0)
                    return;

                Point pos = e.GetPosition(host);
                if (!force)
                {
                    long now = Stopwatch.GetTimestamp();
                    if (now - lastUpdateTimestamp < MinUpdateIntervalTicks)
                    {
                        return;
                    }
                    double dx = pos.X - lastPoint.X;
                    double dy = pos.Y - lastPoint.Y;
                    if (!double.IsNaN(lastPoint.X) && (dx * dx + dy * dy) < MinPointerDeltaSquared)
                    {
                        return;
                    }
                    lastUpdateTimestamp = now;
                }
                else
                {
                    lastUpdateTimestamp = Stopwatch.GetTimestamp();
                }

                lastPoint = pos;
                double nx = Math.Clamp(pos.X / host.ActualWidth, 0.0, 1.0);
                double ny = Math.Clamp(pos.Y / host.ActualHeight, 0.0, 1.0);
                brushOffset.X = nx - 0.5;
                brushOffset.Y = ny - 0.5;
            }

            private void AnimateOpacity(double to, int durationMs)
            {
                if (!SystemParameters.ClientAreaAnimation)
                {
                    overlay.BeginAnimation(UIElement.OpacityProperty, null);
                    overlay.Opacity = to;
                    return;
                }

                var anim = new DoubleAnimation(to, TimeSpan.FromMilliseconds(durationMs))
                {
                    EasingFunction = new CubicEase { EasingMode = EasingMode.EaseOut },
                };
                overlay.BeginAnimation(UIElement.OpacityProperty, anim);
            }
        }

        // ── SoftPanelEntrance (subtle 4px fade-in helper for view switches) ──
        public static void PlaySoftEntrance(UIElement element, double offsetY = 4.0, int durationMs = 150)
        {
            if (element is null) return;
            if (!SystemParameters.ClientAreaAnimation)
            {
                element.Opacity = 1.0;
                return;
            }

            if (element.RenderTransform is not TranslateTransform translate || translate.IsFrozen)
            {
                translate = new TranslateTransform();
                element.RenderTransform = translate;
            }

            var ease = new CubicEase { EasingMode = EasingMode.EaseOut };
            var fade = new DoubleAnimation(0.0, 1.0, TimeSpan.FromMilliseconds(durationMs)) { EasingFunction = ease };
            var slide = new DoubleAnimation(offsetY, 0.0, TimeSpan.FromMilliseconds(durationMs)) { EasingFunction = ease };
            element.BeginAnimation(UIElement.OpacityProperty, fade);
            translate.BeginAnimation(TranslateTransform.YProperty, slide);
        }

        // ── EnableProgressSheen (active-only, theme-aware ProgressBar shimmer) ─
        public static readonly DependencyProperty EnableProgressSheenProperty =
            DependencyProperty.RegisterAttached(
                "EnableProgressSheen",
                typeof(bool),
                typeof(MotionBehaviors),
                new PropertyMetadata(false, OnEnableProgressSheenChanged));

        private static readonly DependencyProperty ProgressSheenControllerProperty =
            DependencyProperty.RegisterAttached(
                "ProgressSheenController",
                typeof(ProgressSheenController),
                typeof(MotionBehaviors),
                new PropertyMetadata(null));

        public static bool GetEnableProgressSheen(DependencyObject obj)
            => (bool)obj.GetValue(EnableProgressSheenProperty);

        public static void SetEnableProgressSheen(DependencyObject obj, bool value)
            => obj.SetValue(EnableProgressSheenProperty, value);

        private static void OnEnableProgressSheenChanged(DependencyObject d, DependencyPropertyChangedEventArgs e)
        {
            if (d is not Border sheen) return;
            var existing = (ProgressSheenController?)sheen.GetValue(ProgressSheenControllerProperty);
            existing?.Detach();
            sheen.ClearValue(ProgressSheenControllerProperty);

            if (e.NewValue is true)
            {
                var controller = new ProgressSheenController(sheen);
                sheen.SetValue(ProgressSheenControllerProperty, controller);
                controller.Attach();
            }
        }

        private sealed class ProgressSheenController
        {
            private readonly Border sheen;
            private ProgressBar? bar;
            private TranslateTransform? slide;
            private Color? lastTint;
            private bool running;

            public ProgressSheenController(Border sheen)
            {
                this.sheen = sheen;
            }

            public void Attach()
            {
                sheen.Loaded += OnLoaded;
                sheen.Unloaded += OnUnloaded;
                sheen.IsVisibleChanged += OnVisibleChanged;
                if (sheen.IsLoaded) BindBar();
            }

            public void Detach()
            {
                sheen.Loaded -= OnLoaded;
                sheen.Unloaded -= OnUnloaded;
                sheen.IsVisibleChanged -= OnVisibleChanged;
                UnbindBar();
            }

            private void OnLoaded(object sender, RoutedEventArgs e) => BindBar();

            private void OnUnloaded(object sender, RoutedEventArgs e) => UnbindBar();

            private void OnVisibleChanged(object sender, DependencyPropertyChangedEventArgs e) => RefreshAnimation();

            private void BindBar()
            {
                UnbindBar();
                bar = sheen.TemplatedParent as ProgressBar;
                if (bar is null) return;
                bar.ValueChanged += OnValueChanged;
                DependencyPropertyDescriptor.FromProperty(ProgressBar.IsIndeterminateProperty, typeof(ProgressBar))
                    ?.AddValueChanged(bar, OnStateChanged);
                RefreshAnimation();
            }

            private void UnbindBar()
            {
                StopAnimation();
                if (bar is null) return;
                bar.ValueChanged -= OnValueChanged;
                DependencyPropertyDescriptor.FromProperty(ProgressBar.IsIndeterminateProperty, typeof(ProgressBar))
                    ?.RemoveValueChanged(bar, OnStateChanged);
                bar = null;
            }

            private void OnValueChanged(object sender, RoutedPropertyChangedEventArgs<double> e) => RefreshAnimation();

            private void OnStateChanged(object? sender, EventArgs e) => RefreshAnimation();

            private void RefreshAnimation()
            {
                bool shouldRun = bar is not null
                    && sheen.IsVisible
                    && SystemParameters.ClientAreaAnimation
                    && (bar.IsIndeterminate || (bar.Value > bar.Minimum && bar.Value < bar.Maximum));

                if (!shouldRun)
                {
                    StopAnimation();
                    return;
                }

                // Derive sheen color from OnPrimary so light-on-dark and dark-on-near-white
                // (e.g. Vercel Minimal dark Primary=#F4F4F5) both remain visibly legible.
                Color tint = (sheen.TryFindResource("OnPrimary") as SolidColorBrush)?.Color
                    ?? Color.FromRgb(255, 255, 255);
                if (running && lastTint == tint) return;

                if (slide is null)
                {
                    slide = new TranslateTransform { X = -1.0 };
                }
                if (lastTint != tint || sheen.Background is null)
                {
                    lastTint = tint;
                    var stops = new GradientStopCollection
                    {
                        new GradientStop(Color.FromArgb(0x00, tint.R, tint.G, tint.B), 0.0),
                        new GradientStop(Color.FromArgb(0xB8, tint.R, tint.G, tint.B), 0.5),
                        new GradientStop(Color.FromArgb(0x00, tint.R, tint.G, tint.B), 1.0),
                    };
                    stops.Freeze();
                    sheen.Background = new LinearGradientBrush
                    {
                        StartPoint = new Point(0, 0),
                        EndPoint = new Point(1, 0),
                        RelativeTransform = slide,
                        GradientStops = stops,
                    };
                }
                sheen.Opacity = 0.28;

                if (running) return;
                running = true;
                var anim = new DoubleAnimation(-1.0, 2.0, TimeSpan.FromMilliseconds(1600))
                {
                    RepeatBehavior = RepeatBehavior.Forever,
                };
                slide.BeginAnimation(TranslateTransform.XProperty, anim);
            }

            private void StopAnimation()
            {
                if (slide is not null)
                {
                    slide.BeginAnimation(TranslateTransform.XProperty, null);
                    slide.X = -1.0;
                }
                sheen.Opacity = 0.0;
                running = false;
            }
        }

        // ── AnimateSlidingPill (GPU Translate + Scale, zero per-frame Width layout) ─
        public static void AnimateSlidingPill(
            Border? pill,
            FrameworkElement? activeTarget,
            FrameworkElement? track,
            bool animate = true,
            int durationMs = 155)
        {
            if (pill is null || activeTarget is null || track is null) return;
            if (activeTarget.ActualWidth <= 0 || track.ActualWidth <= 0) return;

            Point offset = activeTarget.TranslatePoint(new Point(0, 0), track);
            double targetX = Math.Max(0.0, offset.X);
            double targetWidth = activeTarget.ActualWidth;

            ScaleTransform scale;
            TranslateTransform translate;
            if (pill.RenderTransform is TransformGroup group
                && !group.IsFrozen
                && group.Children.Count == 2
                && group.Children[0] is ScaleTransform existingScale
                && group.Children[1] is TranslateTransform existingTranslate)
            {
                scale = existingScale;
                translate = existingTranslate;
            }
            else
            {
                scale = new ScaleTransform(1.0, 1.0);
                translate = new TranslateTransform(targetX, 0.0);
                pill.RenderTransformOrigin = new Point(0.0, 0.5);
                pill.RenderTransform = new TransformGroup { Children = { scale, translate } };
            }

            double previousWidth = !double.IsNaN(pill.Width) && pill.Width > 0
                ? pill.Width * scale.ScaleX
                : 0.0;
            double previousX = translate.X;

            // Single layout write: Width never animates per frame.
            pill.Width = targetWidth;

            if (!animate || !SystemParameters.ClientAreaAnimation || previousWidth <= 0)
            {
                translate.BeginAnimation(TranslateTransform.XProperty, null);
                scale.BeginAnimation(ScaleTransform.ScaleXProperty, null);
                translate.X = targetX;
                scale.ScaleX = 1.0;
                return;
            }

            var ease = new CubicEase { EasingMode = EasingMode.EaseOut };
            var duration = TimeSpan.FromMilliseconds(durationMs);
            translate.BeginAnimation(
                TranslateTransform.XProperty,
                new DoubleAnimation(previousX, targetX, duration) { EasingFunction = ease });

            double startScaleX = Math.Clamp(previousWidth / targetWidth, 0.2, 5.0);
            if (Math.Abs(startScaleX - 1.0) >= 0.005)
            {
                scale.BeginAnimation(
                    ScaleTransform.ScaleXProperty,
                    new DoubleAnimation(startScaleX, 1.0, duration) { EasingFunction = ease });
            }
            else
            {
                scale.BeginAnimation(ScaleTransform.ScaleXProperty, null);
                scale.ScaleX = 1.0;
            }
        }

        // ── TriggerCopyFeedback (Copy -> Check icon morph & subtle scale pop) ─
        private static readonly DependencyProperty CopyFeedbackTokenProperty =
            DependencyProperty.RegisterAttached(
                "CopyFeedbackToken",
                typeof(int),
                typeof(MotionBehaviors),
                new PropertyMetadata(0));

        public static void TriggerCopyFeedback(Button? button, int durationMs = 1200)
        {
            if (button is null) return;
            _ = RunCopyFeedbackAsync(button, durationMs);
        }

        private static async Task RunCopyFeedbackAsync(Button button, int durationMs)
        {
            int token = (int)button.GetValue(CopyFeedbackTokenProperty) + 1;
            button.SetValue(CopyFeedbackTokenProperty, token);

            System.Windows.Shapes.Path? iconPath = FindFirstPath(button);
            Geometry? originalGeometry = iconPath?.Data;
            object? originalStroke = iconPath?.ReadLocalValue(Shape.StrokeProperty);
            object originalBorderBrush = button.ReadLocalValue(Control.BorderBrushProperty);

            if (iconPath is not null && button.TryFindResource("Glyph.Check") is Geometry checkGlyph)
            {
                iconPath.Data = checkGlyph;
                iconPath.SetResourceReference(Shape.StrokeProperty, "Success");
            }
            button.SetResourceReference(Control.BorderBrushProperty, "Success");

            if (SystemParameters.ClientAreaAnimation)
            {
                button.RenderTransformOrigin = new Point(0.5, 0.5);
                if (button.RenderTransform is not ScaleTransform scale || scale.IsFrozen)
                {
                    scale = new ScaleTransform(1.0, 1.0);
                    button.RenderTransform = scale;
                }
                var pop = new DoubleAnimation(0.95, 1.0, TimeSpan.FromMilliseconds(160))
                {
                    EasingFunction = new BackEase { Amplitude = 0.35, EasingMode = EasingMode.EaseOut },
                };
                scale.BeginAnimation(ScaleTransform.ScaleXProperty, pop);
                scale.BeginAnimation(ScaleTransform.ScaleYProperty, pop);
            }

            try
            {
                await Task.Delay(durationMs);
            }
            catch
            {
                return;
            }

            if (button.Dispatcher.HasShutdownStarted || button.Dispatcher.HasShutdownFinished) return;
            if (!button.Dispatcher.CheckAccess())
            {
                await button.Dispatcher.InvokeAsync(() =>
                    RestoreCopyFeedback(button, token, iconPath, originalGeometry, originalStroke, originalBorderBrush));
                return;
            }

            RestoreCopyFeedback(button, token, iconPath, originalGeometry, originalStroke, originalBorderBrush);
        }

        private static void RestoreCopyFeedback(
            Button button,
            int token,
            System.Windows.Shapes.Path? iconPath,
            Geometry? originalGeometry,
            object? originalStroke,
            object originalBorderBrush)
        {
            if (!button.IsLoaded || (int)button.GetValue(CopyFeedbackTokenProperty) != token) return;

            if (iconPath is not null && originalGeometry is not null)
            {
                iconPath.Data = originalGeometry;
                if (originalStroke == DependencyProperty.UnsetValue)
                {
                    iconPath.ClearValue(Shape.StrokeProperty);
                }
                else
                {
                    iconPath.SetValue(Shape.StrokeProperty, originalStroke);
                }
            }

            if (originalBorderBrush == DependencyProperty.UnsetValue)
            {
                button.ClearValue(Control.BorderBrushProperty);
            }
            else
            {
                button.SetValue(Control.BorderBrushProperty, originalBorderBrush);
            }
        }

        private static System.Windows.Shapes.Path? FindFirstPath(DependencyObject root)
        {
            int count = VisualTreeHelper.GetChildrenCount(root);
            for (int i = 0; i < count; i++)
            {
                DependencyObject child = VisualTreeHelper.GetChild(root, i);
                if (child is System.Windows.Shapes.Path path) return path;
                System.Windows.Shapes.Path? nested = FindFirstPath(child);
                if (nested is not null) return nested;
            }
            return null;
        }
    }
}
