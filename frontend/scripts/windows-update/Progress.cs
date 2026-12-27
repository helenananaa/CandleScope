using System;
using System.Drawing;
using System.Globalization;
using System.Threading;
using System.Windows.Forms;

// Only an explicit restart displays a window. Updating at exit stays silent.
// The message pump keeps responding while the worker copies files and waits for NSIS.
internal static class UpdateProgress {
    static volatile string message;
    static readonly bool Chinese = CultureInfo.CurrentUICulture.TwoLetterISOLanguageName == "zh";

    public static void Stage(string zh, string en) {
        message = Chinese ? zh : en;
    }

    public static void Show() {
        Stage("正在检查更新文件…", "Checking update files…");
        var thread = new Thread(Run);
        thread.IsBackground = true;
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
    }

    static void Run() {
        Application.EnableVisualStyles();
        using (var window = new Form())
        using (var timer = new System.Windows.Forms.Timer()) {
            window.Text = "CandleScope";
            window.StartPosition = FormStartPosition.CenterScreen;
            window.FormBorderStyle = FormBorderStyle.FixedDialog;
            window.AutoScaleMode = AutoScaleMode.Dpi;
            window.AutoScaleDimensions = new SizeF(96, 96);
            window.ClientSize = new Size(384, 108);
            window.ControlBox = false;
            window.ShowIcon = false;
            window.FormClosing += delegate(object sender, FormClosingEventArgs e) {
                if (e.CloseReason == CloseReason.UserClosing) e.Cancel = true;
            };
            var label = new Label { Left = 22, Top = 19, Width = 340, Height = 34,
                Text = message, Font = SystemFonts.MessageBoxFont, TextAlign = ContentAlignment.MiddleLeft };
            window.Controls.Add(label);
            window.Controls.Add(new ProgressBar { Left = 22, Top = 62, Width = 340, Height = 9,
                Style = ProgressBarStyle.Marquee, MarqueeAnimationSpeed = 28 });
            timer.Interval = 180;
            timer.Tick += delegate { label.Text = message; };
            timer.Start();
            Application.Run(window);
        }
    }
}
