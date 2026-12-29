using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("BookForge")]
[assembly: AssemblyProduct("BookForge")]
[assembly: AssemblyDescription("Local e-book reader and converter")]
[assembly: AssemblyVersion("1.0.2.0")]
[assembly: AssemblyFileVersion("1.0.2.0")]

internal static class BookForgeLauncher
{
    private const int StartupWatchMs = 15000;

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory;
            string pythonw = Path.Combine(baseDir, @".venv\Scripts\pythonw.exe");
            string pythonExe = Path.Combine(baseDir, @".venv\Scripts\python.exe");
            string targetExe = File.Exists(pythonw) ? pythonw : (File.Exists(pythonExe) ? pythonExe : null);

            if (targetExe == null)
            {
                MessageBox.Show(
                    "BookForge virtual environment was not found.\n\nExpected:\n" + pythonw +
                    "\n\nPlease run start.bat or setup.py to set up BookForge.",
                    "BookForge",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
                return 1;
            }

            StringBuilder arguments = new StringBuilder("-m bookforge");
            if (args != null && args.Length > 0)
            {
                for (int i = 0; i < args.Length; i++)
                {
                    arguments.Append(' ');
                    arguments.Append(QuoteArgument(args[i]));
                }
            }

            ProcessStartInfo startInfo = new ProcessStartInfo();
            startInfo.FileName = targetExe;
            startInfo.Arguments = arguments.ToString();
            startInfo.WorkingDirectory = baseDir;
            startInfo.UseShellExecute = false;
            startInfo.CreateNoWindow = true;

            Process proc = Process.Start(startInfo);
            if (proc == null)
            {
                MessageBox.Show(
                    "BookForge failed to start.",
                    "BookForge",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
                return 1;
            }

            // The app has no console, so a startup failure would otherwise show nothing at all.
            if (proc.WaitForExit(StartupWatchMs) && proc.ExitCode != 0)
            {
                string details = FindStartupError(File.Exists(pythonExe) ? pythonExe : targetExe, baseDir);
                MessageBox.Show(
                    "BookForge could not start.\n\n" +
                    (details.Length > 0 ? details : "Run start.bat to see the full error.") +
                    "\n\nIf files are missing, run start.bat to repair the installation.",
                    "BookForge",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
                return 1;
            }

            return 0;
        }
        catch (Exception ex)
        {
            MessageBox.Show(
                "BookForge could not start:\n\n" + ex.Message,
                "BookForge",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error);
            return 1;
        }
    }

    // Load the app without running it and return the last line of any error, such as a missing package.
    private static string FindStartupError(string python, string baseDir)
    {
        ProcessStartInfo info = new ProcessStartInfo(python, "-c \"import bookforge.__main__\"");
        info.WorkingDirectory = baseDir;
        info.UseShellExecute = false;
        info.CreateNoWindow = true;
        info.RedirectStandardError = true;
        using (Process check = Process.Start(info))
        {
            string[] lines = check.StandardError.ReadToEnd().Trim().Split('\n');
            return lines[lines.Length - 1].Trim();
        }
    }

    // Standard Windows CommandLineToArgvW / MSVC CRT quoting.
    private static string QuoteArgument(string arg)
    {
        if (arg == null)
            return "\"\"";

        if (arg.Length > 0 && arg.IndexOfAny(new char[] { ' ', '\t', '\n', '\v', '"' }) == -1)
            return arg;

        StringBuilder sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        for (int i = 0; i < arg.Length; i++)
        {
            char c = arg[i];
            if (c == '\\')
            {
                backslashes++;
            }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                if (backslashes > 0)
                {
                    sb.Append('\\', backslashes);
                    backslashes = 0;
                }
                sb.Append(c);
            }
        }
        if (backslashes > 0)
            sb.Append('\\', backslashes * 2);
        sb.Append('"');
        return sb.ToString();
    }
}
