// 2>NUL || @GOTO :BATCH
/*
:BATCH
@ECHO OFF

SET HTTPS_PROXY=http://proxy.nagaoka.corp.nuvoton.com:8080
SET NO_PROXY=127.0.0.1,localhost,*.nuvoton.com

PowerShell -ExecutionPolicy RemoteSigned -Command "& { Add-Type -ReferencedAssemblies (@('System','System.Core','System.Collections','System.Runtime','System.Security','System.Runtime.WindowsRuntime')) -TypeDefinition ([string]::Concat((Get-Content -Path '%~0', '%~dp0BleFountain.cs' -Raw -Encoding UTF8))) -Language CSharp; [BleFountain.ReceiveProgram]::Main([string[]]$args) }" -- %*

EXIT /B
*/

/**
 * @file BleReceive.cs
 * @brief Console entry point for receiving files over BLE advertisements.
 */

namespace BleFountain
{
    using System;
    using System.Globalization;
    using System.IO;
    using System.Threading;
    using System.Threading.Tasks;

    /// <summary>Runs the UUID advertisement receiver.</summary>
    public static class ReceiveProgram
    {
        private static volatile bool stopping;

        /// <summary>Validates arguments and saves verified transfers.</summary>
        /// <param name="args">Destination directory.</param>
        /// <returns>Zero on normal shutdown; nonzero on failure.</returns>
        public static int Main(string[] args)
        {
            return MainAsync(args).Result;
        }

        private static async Task<int> MainAsync(string[] args)
        {
            if (args == null || args.Length != 1)
            {
                PrintUsage();
                return 2;
            }
            string directory;
            try
            {
                directory = Path.GetFullPath(args[0]);
                Directory.CreateDirectory(directory);
            }
            catch (Exception error)
            {
                Console.Error.WriteLine(error.Message);
                PrintUsage();
                return 2;
            }

            Receiver receiver = null;
            ConsoleCancelEventHandler cancelHandler = delegate(object sender, ConsoleCancelEventArgs eventArgs)
            {
                eventArgs.Cancel = true;
                stopping = true;
            };
            Console.CancelKeyPress += cancelHandler;
            try
            {
                receiver = new Receiver();
                receiver.TransferCompleted += delegate(object sender, CompletedTransfer transfer)
                {
                    try
                    {
                        string destination = SaveTransfer(directory, transfer);
                        Console.WriteLine("Verified {0} bytes -> {1}", transfer.Data.Length, destination);
                        Console.WriteLine("Transfer {0:X2}: 100% (CRC32 verified).", transfer.TransferId);
                    }
                    catch (Exception error)
                    {
                        Console.Error.WriteLine(error.ToString());
                    }
                };
                receiver.Start();
                Console.WriteLine("Listening for shared UUID-frame advertisements. Press Ctrl+C to stop.");
                DateTime lastStatus = DateTime.UtcNow;
                while (!stopping)
                {
                    await Task.Delay(100);
                    if (DateTime.UtcNow - lastStatus >= TimeSpan.FromSeconds(5))
                    {
                        TransferProgress[] progress = receiver.GetProgress();
                        foreach (TransferProgress item in progress)
                            Console.WriteLine("Transfer {0:X2}: {1}/{2} ({3}%).", item.TransferId, item.Rank, item.TotalBlocks, item.Percentage);
                        lastStatus = DateTime.UtcNow;
                    }
                }
                return 0;
            }
            catch (Exception error)
            {
                Console.Error.WriteLine(error.GetBaseException().Message);
                return 1;
            }
            finally
            {
                if (receiver != null) receiver.Dispose();
                Console.CancelKeyPress -= cancelHandler;
                stopping = false;
            }
        }

        /// <summary>Saves a verified transfer without overwriting existing files.</summary>
        /// <param name="directory">Destination directory.</param><param name="transfer">Verified transfer.</param>
        /// <returns>Full path of the saved file.</returns>
        private static string SaveTransfer(string directory, CompletedTransfer transfer)
        {
            string baseName = String.Format(CultureInfo.InvariantCulture, "ble-{0:X2}", transfer.TransferId);
            int suffix = 0;
            while (true)
            {
                string name = suffix == 0 ? baseName + ".bin" : String.Format(CultureInfo.InvariantCulture, "{0}-{1}.bin", baseName, suffix);
                string path = Path.Combine(directory, name);
                FileStream stream;
                try { stream = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None); }
                catch (IOException) { if (File.Exists(path)) { suffix++; continue; } throw; }
                try
                {
                    stream.Write(transfer.Data, 0, transfer.Data.Length);
                    stream.Dispose();
                    return path;
                }
                catch
                {
                    stream.Dispose();
                    try { File.Delete(path); } catch (IOException) { }
                    throw;
                }
            }
        }

        /// <summary>Prints command-line usage information.</summary>
        private static void PrintUsage()
        {
            Console.Error.WriteLine("Usage: BleReceive.exe <output-directory>");
        }
    }
}
