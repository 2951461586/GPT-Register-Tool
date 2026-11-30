using System.Windows.Media;
using System.Windows.Media.Animation;

namespace SmsWorkbench.Views
{
    public partial class SkeletonOverlay : UserControl
    {
        private readonly Border shimmerSweep;
        private TranslateTransform? sweepTransform;
        private bool animating;

        public SkeletonOverlay()
        {
            InitializeComponent();
            shimmerSweep = (Border)FindName("ShimmerSweep")!;
            Loaded += (_, _) => UpdateAnimation();
            Unloaded += (_, _) => StopAnimation();
            IsVisibleChanged += (_, _) => UpdateAnimation();
        }

        private void UpdateAnimation()
        {
            if (!IsLoaded || !IsVisible || !SystemParameters.ClientAreaAnimation)
            {
                StopAnimation();
                return;
            }

            Color cardColor = (TryFindResource("Surface.Card") as SolidColorBrush)?.Color
                ?? Color.FromRgb(255, 255, 255);
            sweepTransform ??= new TranslateTransform { X = -1.0 };

            shimmerSweep.Background = new LinearGradientBrush
            {
                StartPoint = new Point(0, 0),
                EndPoint = new Point(1, 0),
                RelativeTransform = sweepTransform,
                GradientStops = new GradientStopCollection
                {
                    new GradientStop(Color.FromArgb(0x00, cardColor.R, cardColor.G, cardColor.B), 0.0),
                    new GradientStop(Color.FromArgb(0x78, cardColor.R, cardColor.G, cardColor.B), 0.5),
                    new GradientStop(Color.FromArgb(0x00, cardColor.R, cardColor.G, cardColor.B), 1.0),
                },
            };
            shimmerSweep.Opacity = 1.0;

            if (animating) return;
            animating = true;
            var anim = new DoubleAnimation(-1.0, 2.0, TimeSpan.FromMilliseconds(1450))
            {
                RepeatBehavior = RepeatBehavior.Forever,
            };
            sweepTransform.BeginAnimation(TranslateTransform.XProperty, anim);
        }

        private void StopAnimation()
        {
            if (sweepTransform is not null)
            {
                sweepTransform.BeginAnimation(TranslateTransform.XProperty, null);
                sweepTransform.X = -1.0;
            }
            shimmerSweep.Opacity = 0.0;
            animating = false;
        }
    }
}
