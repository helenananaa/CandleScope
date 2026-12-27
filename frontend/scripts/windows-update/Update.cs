// Built with the .NET Framework compiler included in x64 Windows.
// Runs outside the installation after the Electron process and its sidecars have exited.
// No network access, elevation, shell commands or script interpreters.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Runtime.Versioning;
using Microsoft.Win32;

[assembly: TargetFramework(".NETFramework,Version=v4.8")]

internal static class Update {
    static string root, app, profile, exe, backup, previous, id, version, registry;
    static bool canReopenOriginal;
    static readonly StringComparison Same = StringComparison.OrdinalIgnoreCase;
    static readonly HashSet<string> VolatileFolders = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "updates-v1", "Cache", "Code Cache", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache",
        "ShaderCache", "Crashpad", "logs", "blob_storage"
    };

    static void Require(bool condition) {
        if (!condition) throw new InvalidDataException("Update precondition failed");
    }

    // A valid replay store can exceed MAX_PATH once nested under the backup ID.
    // Use extended absolute names for both ends of file operations. Keep ordinary
    // paths for process arguments, installation receipts and the registry.
    static string Extended(string name) {
        if (name.StartsWith(@"\\?\", StringComparison.Ordinal)) return name;
        string full = Path.GetFullPath(name);
        return full.StartsWith(@"\\", StringComparison.Ordinal)
            ? @"\\?\UNC\" + full.Substring(2) : @"\\?\" + full;
    }

    static void Plain(string name) {
        Require((File.GetAttributes(name) & FileAttributes.ReparsePoint) == 0);
    }

    static void Unique(string directory) {
        Require(!Directory.Exists(directory) && !File.Exists(directory));
        Directory.CreateDirectory(directory);
        Plain(directory);
    }

    static void CopyTree(string from, string to, bool userData) {
        Plain(from);
        Unique(to);
        foreach (string entry in Directory.EnumerateFileSystemEntries(from)) {
            string name = Path.GetFileName(entry);
            if (userData && VolatileFolders.Contains(name)) continue;
            Plain(entry);
            string target = Path.Combine(to, name);
            if (Directory.Exists(entry)) CopyTree(entry, target, false);
            else File.Copy(entry, target);
        }
    }

    static string[] Receipt(string directory) {
        string file = Path.Combine(directory, "resources", "windows-install.txt");
        Plain(file);
        string[] receipt = File.ReadAllLines(file);
        Require(receipt.Length == 4 && app.Equals(receipt[1], Same));
        Require(new FileInfo(Path.Combine(directory, Path.GetFileName(exe))).Length > 0);
        Require(new FileInfo(Path.Combine(directory, "resources", "app.asar")).Length > 0);
        Require(new FileInfo(Path.Combine(directory, "resources", "python-runtime", "python", "python.exe")).Length > 0);
        return receipt;
    }

    static void CheckLocation() {
        using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\" + registry)) {
            Require(key != null && app.Equals(key.GetValue("InstallLocation") as string, Same));
        }
    }

    static void SelectBackup(string value) {
        id = Guid.ParseExact(value, "N").ToString("N");
        backup = Path.Combine(root, "backups", id);
        previous = Path.Combine(Path.GetDirectoryName(app), ".cs-" + id);
    }

    static void SaveRegistry() {
        // NSIS can remove the old uninstall entry before extraction fails.
        using (var writer = new BinaryWriter(File.Create(Path.Combine(backup, "registration")))) {
            foreach (string name in RegistryPaths()) {
                using (var key = Registry.CurrentUser.OpenSubKey(name)) {
                    Require(key != null);
                    string[] values = key.GetValueNames();
                    writer.Write(values.Length);
                    foreach (string field in values) {
                        writer.Write(field);
                        writer.Write((int)key.GetValueKind(field));
                        writer.Write(key.GetValue(field).ToString());
                    }
                }
            }
        }
    }

    static string[] RegistryPaths() {
        return new [] { @"Software\" + registry, @"Software\Microsoft\Windows\CurrentVersion\Uninstall\" + registry };
    }

    static void RestoreRegistry() {
        using (var reader = new BinaryReader(File.OpenRead(Path.Combine(backup, "registration")))) {
            foreach (string name in RegistryPaths()) {
                using (var key = Registry.CurrentUser.CreateSubKey(name)) {
                    int count = reader.ReadInt32();
                    for (int i = 0; i < count; i++) {
                        string field = reader.ReadString();
                        var type = (RegistryValueKind)reader.ReadInt32();
                        string data = reader.ReadString();
                        if (type == RegistryValueKind.DWord) key.SetValue(field, Int32.Parse(data), type);
                        else if (type == RegistryValueKind.String) key.SetValue(field, data, type);
                    }
                }
            }
        }
    }

    // Keep an undo list until the complete profile and program have changed over.
    static void Move(string source, string target, Stack<Action> undo) {
        source = Extended(source);
        target = Extended(target);
        Plain(source);
        if (Directory.Exists(source)) {
            Directory.Move(source, target);
            undo.Push(delegate { Directory.Move(target, source); });
        } else {
            File.Move(source, target);
            undo.Push(delegate { File.Move(target, source); });
        }
    }

    static void Restore(bool includeData) {
        UpdateProgress.Stage("正在恢复之前的版本…", "Restoring the previous version…");
        Plain(backup);
        Plain(previous);
        Require(Receipt(previous)[2] == registry);
        var undo = new Stack<Action>();
        try {
            if (includeData) {
                // Never erase the failed version's data. Preserve it next to the cold backup.
                string saved = Extended(Path.Combine(backup, "profile"));
                Plain(saved);
                string failed = Extended(Path.Combine(backup, "after-update"));
                Unique(failed);
                undo.Push(delegate { Directory.Delete(failed, false); });
                foreach (string item in Directory.GetFileSystemEntries(Extended(profile))) {
                    string name = Path.GetFileName(item);
                    if (!VolatileFolders.Contains(name)) Move(item, Path.Combine(failed, name), undo);
                }
                foreach (string item in Directory.GetFileSystemEntries(saved)) {
                    Move(item, Path.Combine(Extended(profile), Path.GetFileName(item)), undo);
                }
            }
            if (Directory.Exists(app)) Move(app, app + ".failed-" + id, undo);
            Move(previous, app, undo);
            RestoreRegistry();
        } catch (Exception first) {
            var errors = new List<Exception> { first };
            while (undo.Count != 0) {
                try { undo.Pop()(); }
                catch (Exception failure) { errors.Add(failure); }
            }
            throw new AggregateException(errors);
        }
        File.Delete(Path.Combine(root, "pending"));
        Result("restored");
    }

    static bool Install(string file, string digest, string target) {
        SelectBackup(Guid.NewGuid().ToString("N"));
        Plain(file);
        // Hold this handle from verification through process exit: no writer or rename.
        using (var input = File.Open(file, FileMode.Open, FileAccess.Read, FileShare.Read))
        using (var sha = SHA256.Create()) {
            Require(BitConverter.ToString(sha.ComputeHash(input)).Replace("-", "").Equals(digest, Same));
            CheckLocation();
            UpdateProgress.Stage("正在检查可用空间…", "Checking free disk space…");
            CheckSpace();
            Plain(Directory.CreateDirectory(Path.GetDirectoryName(backup)).FullName);
            Unique(backup);
            SaveRegistry();
            UpdateProgress.Stage("正在备份本地数据和程序…", "Backing up local data and the app…");
            CopyTree(Extended(profile), Extended(Path.Combine(backup, "profile")), true);
            CopyTree(Extended(app), Extended(previous), false);
            Require(Receipt(previous)[0] == version);
            CheckLocation();
            File.WriteAllText(Path.Combine(root, "pending"), id + "\n" + target, Encoding.ASCII);
            canReopenOriginal = false;
            try {
                UpdateProgress.Stage("正在安装 CandleScope " + target + "…", "Installing CandleScope " + target + "…");
                // NSIS reads the unquoted /D= argument through the end of the line.
                var start = new ProcessStartInfo(file, "/S /currentuser --updated /D=" + app) {
                    UseShellExecute = false, WorkingDirectory = root, CreateNoWindow = true
                };
                using (var installer = Process.Start(start)) {
                    installer.WaitForExit();
                    // The NSIS preflight found a live instance and made no changes.
                    // Leave its working directory and registry alone.
                    if (installer.ExitCode == 32 && Receipt(app)[0] == version) {
                        File.Delete(Path.Combine(root, "pending"));
                        return false;
                    }
                    Require(installer.ExitCode == 0);
                }
                string[] installed = Receipt(app);
                Require(installed[0] == target && installed[2] == registry);
                CheckLocation();
            } catch {
                Restore(false);
                return false;
            }
        }
        return true;
    }

    static long Bytes(string folder, bool userData) {
        long size = 0;
        foreach (string entry in Directory.EnumerateFileSystemEntries(folder)) {
            if (userData && VolatileFolders.Contains(Path.GetFileName(entry))) continue;
            Plain(entry);
            size += Directory.Exists(entry) ? Bytes(entry, false) : new FileInfo(entry).Length;
        }
        return size;
    }

    static void CheckSpace() {
        // Reserve a full cold copy, the new application and some installation headroom.
        long program = Bytes(Extended(app), false) * 2 + 512L * 1024 * 1024;
        long data = Bytes(Extended(profile), true) + 256L * 1024 * 1024;
        var volume = new DriveInfo(Path.GetPathRoot(app));
        var storage = new DriveInfo(Path.GetPathRoot(profile));
        Require(storage.AvailableFreeSpace >= data);
        Require(volume.AvailableFreeSpace >= program + (volume.Name.Equals(storage.Name, Same) ? data : 0));
    }

    static void Result(string text) {
        File.WriteAllText(Path.Combine(root, "result"), text, Encoding.ASCII);
    }

    static int Main(string[] args) {
        AppContext.SetSwitch("Switch.System.IO.UseLegacyPathHandling", false);
        AppContext.SetSwitch("Switch.System.IO.BlockLongPaths", false);
        // parent PID, executable, profile, version, action, [target version, installer hash]
        if (args.Length != 5 && args.Length != 7) return 2;
        try {
            exe = Path.GetFullPath(args[1]);
            app = Path.GetDirectoryName(exe);
            profile = Path.GetFullPath(args[2]);
            root = Path.Combine(profile, "updates-v1");
            version = args[3];
            bool recovery = args[4] == "restore";
            Require(Directory.GetParent(app) != null && Directory.GetParent(profile) != null);
            Require(!profile.StartsWith(app + "\\", Same) && !app.StartsWith(profile + "\\", Same) && !profile.Equals(app, Same));
            Plain(app);
            Plain(profile);
            Plain(root);
            string[] receipt = Receipt(app);
            Require(version == receipt[0]);
            registry = Guid.Parse(receipt[2]).ToString();
            CheckLocation();
            using (var active = File.Open(Path.Combine(root, "active"), FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None))
            using (var parent = Process.GetProcessById(Int32.Parse(args[0]))) {
                Require(exe.Equals(parent.MainModule.FileName, Same));
                File.WriteAllText(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "accepted"), "1");
                if (!parent.WaitForExit(60000)) return 3;
                Result("failed");
                if (args[4] != "exit" && Environment.UserInteractive) UpdateProgress.Show();
                if (recovery) {
                    string[] pending = File.ReadAllLines(Path.Combine(root, "pending"));
                    Require(pending[1] == version);
                    SelectBackup(pending[0]);
                    Restore(true);
                } else {
                    Require(args[4] == "restart" || args[4] == "exit");
                    canReopenOriginal = args[4] == "restart";
                    string target = Version.Parse(args[5]).ToString(3);
                    Require(Version.Parse(target) > Version.Parse(version));
                    string setup = Path.Combine(root, "CandleScope-" + target + "-windows-x64-setup.exe");
                    if (Install(setup, args[6], target)) Result("installed");
                }
            }
            if (args[4] != "exit") {
                UpdateProgress.Stage("正在重新打开 CandleScope…", "Reopening CandleScope…");
                Process.Start(new ProcessStartInfo(exe) { UseShellExecute = false, WorkingDirectory = app });
            }
            return 0;
        } catch (Exception ex) {
            try {
                File.WriteAllText(Path.Combine(root, "failure.log"), DateTime.UtcNow.ToString("O") + " " + ex.GetType().Name + " " + ex.HResult);
                if (canReopenOriginal && File.Exists(exe)) {
                    Process.Start(new ProcessStartInfo(exe) { UseShellExecute = false, WorkingDirectory = app });
                }
            } catch (Exception) { return 4; }
            return 1;
        }
    }
}
