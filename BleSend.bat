// 2>NUL || @GOTO :BATCH
/*
:BATCH
@ECHO OFF

SET HTTPS_PROXY=http://proxy.nagaoka.corp.nuvoton.com:8080
SET NO_PROXY=127.0.0.1,localhost,*.nuvoton.com

PowerShell -ExecutionPolicy RemoteSigned -Command "& { Add-Type -ReferencedAssemblies (@('System.dll','System.Core.dll','System.Collections.dll','System.Runtime.dll','System.Security.dll','System.Runtime.WindowsRuntime.dll')) -TypeDefinition ([string]::Concat((Get-Content -Path '%~0', '%~dp0BleFountain.cs' -Raw -Encoding UTF8))) -Language CSharp; [BleFountain.SendProgram]::Main([string[]]$args) }" -- %*

EXIT /B
*/

/**
 * @file BleSend.cs
 * @brief Console entry point for broadcasting a file over BLE advertisements.
 */

namespace BleFountain
{
    using System;
    using System.IO;
    using System.Threading;
    using System.Threading.Tasks;

    /// <summary>Runs the UUID advertisement broadcaster.</summary>
    public static class SendProgram
    {
        private static volatile bool stopping;

        /// <summary>Validates arguments and broadcasts a file until Ctrl+C.</summary>
        /// <param name="args">Input path and optional advertisement interval in milliseconds.</param>
        /// <returns>Zero on normal shutdown; nonzero on failure.</returns>
        public static int Main(string[] args)
        {
            return MainAsync(args).Result;
        }

        private static async Task<int> MainAsync(string[] args)
        {
            if (args == null || args.Length < 1 || args.Length > 2)
            {
                PrintUsage();
                return 2;
            }
            string path;
            int interval;
            try
            {
                path = Path.GetFullPath(args[0]);
                if (!File.Exists(path)) throw new FileNotFoundException("Input file was not found.", path);
                interval = args.Length == 2 ? Int32.Parse(args[1]) : 20;
                if (interval < 20 || interval > 10000) throw new ArgumentOutOfRangeException("interval", "Interval must be between 20 and 10000 milliseconds.");
            }
            catch (Exception error)
            {
                Console.Error.WriteLine(error.Message);
                PrintUsage();
                return 2;
            }

            Broadcaster broadcaster = null;
            ConsoleCancelEventHandler cancelHandler = delegate(object sender, ConsoleCancelEventArgs eventArgs)
            {
                eventArgs.Cancel = true;
                stopping = true;
            };
            Console.CancelKeyPress += cancelHandler;
            try
            {
                broadcaster = new Broadcaster(path, interval);
                Console.WriteLine("Broadcasting {0} bytes as transfer {1:X2}. Press Ctrl+C to stop.", new FileInfo(path).Length, broadcaster.TransferId);
                broadcaster.Start();
                while (!stopping)
                {
                    if (broadcaster.LastError != null) throw new InvalidOperationException(broadcaster.LastError);
                    await Task.Delay(200);
                }
                return 0;
            }
            catch (Exception error)
            {
                Console.Error.WriteLine(error.ToString());
                return 1;
            }
            finally
            {
                if (broadcaster != null) broadcaster.Dispose();
                Console.CancelKeyPress -= cancelHandler;
                stopping = false;
            }
        }

        /// <summary>Prints command-line usage information.</summary>
        private static void PrintUsage()
        {
            Console.Error.WriteLine("Usage: BleSend.exe <input-file> [interval-ms]");
        }
    }
}
