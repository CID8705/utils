/**
 * @file BleFountain.cs
 * @brief Connectionless BLE advertisement fountain broadcaster and receiver.
 */

namespace BleFountain
{
    using System;
    using System.Collections;
    using System.Collections.Generic;
    using System.IO;
    using System.Linq;
    using System.Reflection;
    using System.Threading;
    using System.Threading.Tasks;
    using System.Linq.Expressions;

    /// <summary>One UUID-carried data frame.</summary>
    public sealed class Frame
    {
        /// <summary>Stream identifier (0x00 = manifest).</summary>
        public byte StreamId;
        /// <summary>PRNG key/seed for symbol generation.</summary>
        public ushort Key;
        /// <summary>Frame data fragment.</summary>
        public byte[] Payload;
    }

    /// <summary>Verified file transfer result.</summary>
    public sealed class CompletedTransfer
    {
        /// <summary>Stream identifier.</summary>
        public byte StreamId;
        /// <summary>Backward-compatible transfer identifier alias.</summary>
        public ushort TransferId { get { return StreamId; } set { StreamId = (byte)value; } }
        /// <summary>Reconstructed file data.</summary>
        public byte[] Data;
    }

    /// <summary>Snapshot of one transfer's fountain decoding progress.</summary>
    public sealed class TransferProgress
    {
        /// <summary>Stream identifier.</summary>
        public byte StreamId;
        /// <summary>Backward-compatible transfer identifier alias.</summary>
        public ushort TransferId { get { return StreamId; } set { StreamId = (byte)value; } }
        /// <summary>Number of independent fountain equations.</summary>
        public int Rank;
        /// <summary>Total source blocks specified by the manifest.</summary>
        public uint TotalBlocks;
        /// <summary>Progress percentage, capped below completion until verification succeeds.</summary>
        public int Percentage;
    }

    /// <summary>Encodes and decodes the UUID-only wire format.</summary>
    public static class Protocol
    {
        /// <summary>Stream ID reserved for the manifest frame.</summary>
        public const byte ManifestStreamId = 0;
        /// <summary>Bytes available for each UUID advertisement frame.</summary>
        public const int PayloadSize = 13;
        /// <summary>Source block size for the UUID advertisement transport.</summary>
        public const int BlockSize = PayloadSize;
        /// <summary>UUID advertisement frame wire size.</summary>
        public const int FrameSize = 16;
        /// <summary>Bytes in the UUID frame header (StreamID 1 + Key 2).</summary>
        public const int HeaderSize = 3;
        /// <summary>Fixed LDPC code rate (systematic, H=[A|I]).</summary>
        public const float LdpcRate = 1.0f;

        /// <summary>Creates a UUID whose 128-bit value contains one frame.</summary>
        /// <param name="streamId">Stream identifier.</param>
        /// <param name="key">PRNG key/seed.</param>
        /// <param name="payload">Zero to thirteen data bytes.</param>
        /// <returns>UUID advertisement value.</returns>
        public static Guid Encode(byte streamId, ushort key, byte[] payload)
        {
            if (payload == null || payload.Length > PayloadSize) throw new ArgumentOutOfRangeException("payload");
            byte[] wire = new byte[FrameSize];
            wire[0] = streamId;
            wire[1] = (byte)key; wire[2] = (byte)(key >> 8);
            Buffer.BlockCopy(payload, 0, wire, HeaderSize, payload.Length);
            byte[] guidBytes = (byte[])wire.Clone();
            SwapPublic(guidBytes, 0, 3); SwapPublic(guidBytes, 1, 2); SwapPublic(guidBytes, 4, 5); SwapPublic(guidBytes, 6, 7);
            return new Guid(guidBytes);
        }

        /// <summary>Decodes a UUID advertisement value.</summary>
        /// <param name="value">Received service UUID.</param>
        /// <returns>Decoded frame, or null for unrelated UUIDs.</returns>
        public static Frame Decode(Guid value)
        {
            byte[] wire = value.ToByteArray();
            SwapPublic(wire, 0, 3); SwapPublic(wire, 1, 2); SwapPublic(wire, 4, 5); SwapPublic(wire, 6, 7);
            Frame frame = new Frame();
            frame.StreamId = wire[0];
            frame.Key = (ushort)(wire[1] | (wire[2] << 8));
            frame.Payload = new byte[PayloadSize]; Buffer.BlockCopy(wire, HeaderSize, frame.Payload, 0, PayloadSize);
            return frame;
        }

        /// <summary>Builds a one-frame manifest containing the file size and transfer identifier.</summary>
        /// <param name="streamId">Stream identifier (must be 0x00 for manifest).</param>
        /// <param name="length">Original byte count.</param>
        /// <param name="transferId">Data stream identifier (0x01-0xFF) this manifest belongs to.</param>
        /// <param name="crc32">CRC32 checksum of the file data.</param>
        /// <returns>Serialized manifest frame bytes.</returns>
        public static byte[] EncodeManifest(byte streamId, uint length, uint transferId, uint crc32)
        {
            byte[] bytes = new byte[FrameSize];
            bytes[0] = streamId; // 0x00 for manifest
            for (int i = 0; i < 4; i++) bytes[3 + i] = (byte)(transferId >> (i * 8));
            for (int i = 0; i < 4; i++) bytes[7 + i] = (byte)(crc32 >> (i * 8));
            for (int i = 0; i < 4; i++) bytes[11 + i] = (byte)(length >> (i * 8));
            return bytes;
        }

        /// <summary>Builds a manifest Guid using the same byte order as symbol frames.</summary>
        /// <param name="manifest">Serialized manifest frame bytes.</param>
        /// <returns>Guid whose byte array matches the symbol-frame wire order.</returns>
        public static Guid EncodeManifestAsGuid(byte[] manifest)
        {
            if (manifest == null || manifest.Length != FrameSize) throw new ArgumentOutOfRangeException("manifest");
            byte[] guidBytes = (byte[])manifest.Clone();
            SwapPublic(guidBytes, 0, 3); SwapPublic(guidBytes, 1, 2); SwapPublic(guidBytes, 4, 5); SwapPublic(guidBytes, 6, 7);
            return new Guid(guidBytes);
        }

        /// <summary>Reads a validated transfer manifest.</summary>
        /// <param name="bytes">Serialized manifest frame bytes.</param>
        /// <param name="streamId">Expected stream identifier.</param>
        /// <param name="length">Original byte count.</param>
        /// <param name="transferId">Data stream identifier this manifest belongs to.</param>
        /// <param name="crc32">CRC32 checksum of the file data.</param>
        public static void DecodeManifest(byte[] bytes, byte streamId, out uint length, out uint transferId, out uint crc32)
        {
            if (bytes == null || bytes.Length != FrameSize) throw new InvalidDataException("Invalid manifest length.");
            if (bytes[0] != ManifestStreamId) throw new InvalidDataException("Not a manifest frame.");
            transferId = 0;
            for (int i = 0; i < 4; i++) transferId |= (uint)bytes[3 + i] << (i * 8);
            crc32 = 0;
            for (int i = 0; i < 4; i++) crc32 |= (uint)bytes[7 + i] << (i * 8);
            length = 0;
            for (int i = 0; i < 4; i++) length |= (uint)bytes[11 + i] << (i * 8);
        }

        /// <summary>Computes the CRC32 checksum of a byte array.</summary>
        /// <param name="data">Data to checksum.</param><returns>CRC32 value.</returns>
        public static uint Crc32(byte[] data)
        {
            uint crc = 0xFFFFFFFFu;
            for (int i = 0; i < data.Length; i++)
            {
                crc ^= data[i];
                for (int bit = 0; bit < 8; bit++)
                {
                    bool lsb = (crc & 1u) != 0u;
                    crc >>= 1;
                    if (lsb) crc ^= 0xEDB88320u;
                }
            }
            return crc ^ 0xFFFFFFFFu;
        }

        private static int[] gfExp = new int[512];
        private static int[] gfLog = new int[256];

        static Protocol()
        {
            int v = 1;
            for (int i = 0; i < 255; i++) { gfExp[i] = v; gfLog[v] = i; v <<= 1; if ((v & 0x100) != 0) v ^= 0x11D; }
            for (int i = 255; i < 512; i++) gfExp[i] = gfExp[i - 255];
        }

        /// <summary>Computes one product in GF(256) (irreducible polynomial 0x11D).</summary>
        /// <param name="a">First factor.</param><param name="b">Second factor.</param><returns>Product.</returns>
        public static byte GfMul(byte a, byte b)
        {
            if (a == 0 || b == 0) return 0;
            return (byte)gfExp[gfLog[a] + gfLog[b]];
        }

        /// <summary>Computes the multiplicative inverse in GF(256).</summary>
        /// <param name="a">Nonzero element.</param><returns>Inverse (0 for input 0).</returns>
        public static byte GfInv(byte a)
        {
            if (a == 0) return 0;
            return (byte)gfExp[255 - gfLog[a]];
        }

        /// <summary>Reads one deterministic fountain symbol: selected block indexes and GF(256) coefficients.</summary>
        /// <param name="key">PRNG key/seed.</param>
        /// <param name="count">Source block count.</param>
        /// <param name="indexes">Selected block indexes, sorted ascending.</param>
        /// <param name="coeffs">Coefficients per source block (zero for unselected blocks).</param>
        public static void GetSymbol(ushort key, int count, out int[] indexes, out byte[] coeffs)
        {
            indexes = new int[0];
            coeffs = new byte[0];
            if (count <= 0) return;
            if (key < count)
            {
                indexes = new int[] { (int)key };
                coeffs = new byte[count];
                coeffs[(int)key] = 1;
                return;
            }
            Random random = new Random(unchecked((int)key) ^ count ^ 0x51f15e);
            int degree = random.Next(2) == 0 ? 1 : 2 + random.Next(Math.Min(7, Math.Max(1, count - 1)));
            degree = Math.Min(degree, count);
            HashSet<int> selected = new HashSet<int>();
            while (selected.Count < degree) selected.Add(random.Next(count));
            int[] sorted = new int[selected.Count]; selected.CopyTo(sorted); Array.Sort(sorted);
            indexes = sorted;
            coeffs = new byte[count];
            for (int i = 0; i < sorted.Length; i++)
            {
                int c = random.Next(256);
                if (c == 0) c = 1;
                coeffs[sorted[i]] = (byte)c;
            }
        }

        /// <summary>Combines one source block into a symbol using XOR.</summary>
        /// <param name="target">Symbol buffer.</param>
        /// <param name="source">Source block.</param>
        public static void Xor(byte[] target, byte[] source)
        {
            for (int i = 0; i < target.Length; i++) target[i] ^= source[i];
        }

        /// <summary>Swaps two byte positions.</summary>
        /// <param name="bytes">Byte array.</param><param name="left">First index.</param><param name="right">Second index.</param>
        public static void SwapPublic(byte[] bytes, int left, int right) { byte value = bytes[left]; bytes[left] = bytes[right]; bytes[right] = value; }
    }

    /// <summary>Binary LDPC codec over GF(2) for erasure correction of fountain blocks.</summary>
    public sealed class LdpcCodec
    {
        /// <summary>Number of information blocks.</summary>
        public int K { get; private set; }
        /// <summary>Number of codeword blocks (K + parity).</summary>
        public int N { get; private set; }
        /// <summary>Number of parity blocks.</summary>
        public int R { get { return N - K; } }
        /// <summary>Deterministic matrix generation seed.</summary>
        public uint Seed { get; private set; }
        private List<HashSet<int>> _aCols;

        /// <summary>Initializes LDPC parameters and generates the parity-check matrix from a seed.</summary>
        /// <param name="k">Information block count.</param><param name="n">Codeword block count.</param><param name="seed">Matrix generation seed.</param>
        public LdpcCodec(int k, int n, uint seed)
        {
            K = k; N = n; Seed = seed;
            _aCols = new List<HashSet<int>>();
            GenerateMatrix();
        }

        private void GenerateMatrix()
        {
            Random rng = new Random(unchecked((int)Seed));
            int dV = 3;
            for (int col = 0; col < K; col++)
            {
                HashSet<int> rows = new HashSet<int>();
                int target = Math.Min(dV, N - K);
                while (rows.Count < target) rows.Add(rng.Next(N - K));
                _aCols.Add(rows);
            }
        }

        /// <summary>Encodes K information blocks into N codeword blocks (systematic).</summary>
        /// <param name="infoBlocks">K information blocks, each Protocol.BlockSize bytes.</param><returns>N codeword blocks.</returns>
        public byte[][] Encode(byte[][] infoBlocks)
        {
            if (infoBlocks == null || infoBlocks.Length != K) throw new ArgumentException("infoBlocks");
            int size = Protocol.BlockSize;
            byte[][] parity = new byte[R][];
            for (int row = 0; row < R; row++)
            {
                parity[row] = new byte[size];
                for (int col = 0; col < K; col++)
                {
                    if (_aCols[col].Contains(row))
                    {
                        byte[] block = infoBlocks[col];
                        for (int i = 0; i < size; i++) parity[row][i] ^= block[i];
                    }
                }
            }
            byte[][] codeword = new byte[N][];
            Array.Copy(infoBlocks, 0, codeword, 0, K);
            Array.Copy(parity, 0, codeword, K, R);
            return codeword;
        }

        /// <summary>Recovers erased blocks via GF(2) Gaussian elimination.</summary>
        /// <param name="known">Received codeword blocks by index.</param><param name="erased">Indices to recover.</param><returns>Recovered blocks, or None if unrecoverable.</returns>
        public Dictionary<int, byte[]> Decode(Dictionary<int, byte[]> known, List<int> erased)
        {
            if (erased == null || erased.Count == 0) return new Dictionary<int, byte[]>();
            if (known == null || known.Count == 0) return null;
            int size = Protocol.BlockSize;
            HashSet<int> erasedSet = new HashSet<int>(erased);

            List<KeyValuePair<HashSet<int>, byte[]>> eqRows = new List<KeyValuePair<HashSet<int>, byte[]>>();
            for (int row = 0; row < R; row++)
            {
                HashSet<int> coeffs = new HashSet<int>();
                byte[] rhs = new byte[size];
                int parityIdx = K + row;
                if (erasedSet.Contains(parityIdx)) coeffs.Add(parityIdx);
                else if (known.ContainsKey(parityIdx))
                {
                    byte[] pblock = known[parityIdx];
                    for (int b = 0; b < size; b++) rhs[b] ^= pblock[b];
                }
                for (int col = 0; col < K; col++)
                {
                    if (_aCols[col].Contains(row))
                    {
                        if (erasedSet.Contains(col)) coeffs.Add(col);
                        else if (known.ContainsKey(col))
                        {
                            byte[] iblock = known[col];
                            for (int b = 0; b < size; b++) rhs[b] ^= iblock[b];
                        }
                    }
                }
                if (coeffs.Count > 0) eqRows.Add(new KeyValuePair<HashSet<int>, byte[]>(coeffs, rhs));
            }

            Dictionary<int, int> pivotRows = new Dictionary<int, int>();
            int rowIdx = 0;
            foreach (int col in erased)
            {
                int pivot = -1;
                for (int i = rowIdx; i < eqRows.Count; i++)
                {
                    if (eqRows[i].Key.Contains(col)) { pivot = i; break; }
                }
                if (pivot < 0) continue;
                var tmp = eqRows[rowIdx]; eqRows[rowIdx] = eqRows[pivot]; eqRows[pivot] = tmp;
                HashSet<int> coeffsP = eqRows[rowIdx].Key;
                byte[] rhsP = eqRows[rowIdx].Value;
                for (int i = 0; i < eqRows.Count; i++)
                {
                    if (i == rowIdx) continue;
                    HashSet<int> coeffsI = eqRows[i].Key;
                    byte[] rhsI = eqRows[i].Value;
                    if (coeffsI.Contains(col))
                    {
                        HashSet<int> newCoeffs = new HashSet<int>(coeffsI);
                        foreach (int c in coeffsP)
                        {
                            if (newCoeffs.Contains(c)) newCoeffs.Remove(c); else newCoeffs.Add(c);
                        }
                        byte[] newRhs = new byte[size];
                        for (int b = 0; b < size; b++) newRhs[b] = (byte)(rhsI[b] ^ rhsP[b]);
                        eqRows[i] = new KeyValuePair<HashSet<int>, byte[]>(newCoeffs, newRhs);
                    }
                }
                pivotRows[col] = rowIdx;
                rowIdx++;
                if (rowIdx >= eqRows.Count) break;
            }

            Dictionary<int, byte[]> resolved = new Dictionary<int, byte[]>();
            foreach (int col in pivotRows.Keys.OrderByDescending(c => pivotRows[c]))
            {
                int ri = pivotRows[col];
                HashSet<int> coeffs = eqRows[ri].Key;
                byte[] rhs = eqRows[ri].Value;
                List<int> unresolved = new List<int>();
                foreach (int c in coeffs)
                    if (erasedSet.Contains(c) && c != col && !resolved.ContainsKey(c)) unresolved.Add(c);
                if (unresolved.Count > 0) continue;
                byte[] val = (byte[])rhs.Clone();
                foreach (int c in coeffs)
                {
                    if (c == col) continue;
                    if (resolved.ContainsKey(c))
                    {
                        byte[] rblock = resolved[c];
                        for (int b = 0; b < size; b++) val[b] ^= rblock[b];
                    }
                }
                resolved[col] = val;
            }

            Dictionary<int, byte[]> recovered = new Dictionary<int, byte[]>();
            foreach (int idx in erased)
            {
                if (!resolved.ContainsKey(idx)) return null;
                recovered[idx] = resolved[idx];
            }
            return recovered;
        }

        /// <summary>Recovers missing source blocks using only the known parity blocks.</summary>
        /// <param name="known">Received codeword blocks by index.</param>
        /// <param name="missingSource">Source block indices to recover.</param>
        /// <returns>Recovered source blocks, or null if not recoverable.</returns>
        public Dictionary<int, byte[]> RecoverSource(Dictionary<int, byte[]> known, List<int> missingSource)
        {
            if (missingSource == null || missingSource.Count == 0) return new Dictionary<int, byte[]>();
            if (known == null || known.Count == 0) return null;
            int size = Protocol.BlockSize;
            HashSet<int> missingSet = new HashSet<int>(missingSource);
            List<KeyValuePair<HashSet<int>, byte[]>> eqRows = new List<KeyValuePair<HashSet<int>, byte[]>>();
            for (int row = 0; row < R; row++)
            {
                int parityIdx = K + row;
                if (!known.ContainsKey(parityIdx)) continue;
                HashSet<int> coeffs = new HashSet<int>();
                byte[] rhs = new byte[size];
                byte[] parityBlock = known[parityIdx];
                for (int b = 0; b < size; b++) rhs[b] = parityBlock[b];
                for (int col = 0; col < K; col++)
                {
                    if (_aCols[col].Contains(row))
                    {
                        if (missingSet.Contains(col)) coeffs.Add(col);
                        else if (known.ContainsKey(col))
                        {
                            byte[] block = known[col];
                            for (int b = 0; b < size; b++) rhs[b] ^= block[b];
                        }
                    }
                }
                if (coeffs.Count > 0) eqRows.Add(new KeyValuePair<HashSet<int>, byte[]>(coeffs, rhs));
            }
            Dictionary<int, int> pivotRows = new Dictionary<int, int>();
            int rowIdx = 0;
            foreach (int col in missingSource)
            {
                int pivot = -1;
                for (int i = rowIdx; i < eqRows.Count; i++)
                {
                    if (eqRows[i].Key.Contains(col)) { pivot = i; break; }
                }
                if (pivot < 0) continue;
                var tmp = eqRows[rowIdx]; eqRows[rowIdx] = eqRows[pivot]; eqRows[pivot] = tmp;
                HashSet<int> coeffsP = eqRows[rowIdx].Key;
                byte[] rhsP = eqRows[rowIdx].Value;
                for (int i = 0; i < eqRows.Count; i++)
                {
                    if (i == rowIdx) continue;
                    HashSet<int> coeffsI = eqRows[i].Key;
                    byte[] rhsI = eqRows[i].Value;
                    if (coeffsI.Contains(col))
                    {
                        HashSet<int> newCoeffs = new HashSet<int>(coeffsI);
                        foreach (int c in coeffsP)
                        {
                            if (newCoeffs.Contains(c)) newCoeffs.Remove(c); else newCoeffs.Add(c);
                        }
                        byte[] newRhs = new byte[size];
                        for (int b = 0; b < size; b++) newRhs[b] = (byte)(rhsI[b] ^ rhsP[b]);
                        eqRows[i] = new KeyValuePair<HashSet<int>, byte[]>(newCoeffs, newRhs);
                    }
                }
                pivotRows[col] = rowIdx;
                rowIdx++;
                if (rowIdx >= eqRows.Count) break;
            }
            Dictionary<int, byte[]> resolved = new Dictionary<int, byte[]>();
            foreach (int col in pivotRows.Keys.OrderByDescending(c => pivotRows[c]))
            {
                int ri = pivotRows[col];
                HashSet<int> coeffs = eqRows[ri].Key;
                byte[] rhs = eqRows[ri].Value;
                List<int> unresolved = new List<int>();
                foreach (int c in coeffs)
                    if (missingSet.Contains(c) && c != col && !resolved.ContainsKey(c)) unresolved.Add(c);
                if (unresolved.Count > 0) continue;
                byte[] val = (byte[])rhs.Clone();
                foreach (int c in coeffs)
                {
                    if (c == col) continue;
                    if (resolved.ContainsKey(c))
                    {
                        byte[] rblock = resolved[c];
                        for (int b = 0; b < size; b++) val[b] ^= rblock[b];
                    }
                }
                resolved[col] = val;
            }
            if (resolved.Count != missingSet.Count) return null;
            Dictionary<int, byte[]> recovered = new Dictionary<int, byte[]>();
            foreach (int idx in missingSource) recovered[idx] = resolved[idx];
            return recovered;
        }
    }

    /// <summary>Creates the Windows Runtime objects used for BLE UUID advertisements.</summary>
    internal static class WinRt
    {
        /// <summary>Loads a Windows Runtime type.</summary>
        /// <param name="name">Runtime type name.</param><returns>Resolved type.</returns>
        public static Type Type(string name) { return System.Type.GetType(name + ", Windows, ContentType=WindowsRuntime", true); }

        /// <summary>Creates a Windows Runtime instance.</summary>
        /// <param name="name">Runtime type name.</param><returns>Created instance.</returns>
        public static object Create(string name) { return Activator.CreateInstance(Type(name)); }

        /// <summary>Copies bytes into a Windows Runtime buffer.</summary>
        /// <param name="bytes">Bytes to copy.</param><returns>Windows Runtime buffer.</returns>
        public static object Buffer(byte[] bytes)
        {
            Type writerType = Type("Windows.Storage.Streams.DataWriter");
            object writer = Activator.CreateInstance(writerType);
            writerType.GetMethod("WriteBytes").Invoke(writer, new object[] { bytes });
            object buffer = writerType.GetMethod("DetachBuffer").Invoke(writer, null);
            IDisposable disposable = writer as IDisposable; if (disposable != null) disposable.Dispose();
            return buffer;
        }

        /// <summary>Copies a Windows Runtime buffer into a byte array.</summary>
        /// <param name="buffer">Windows Runtime buffer.</param><returns>Copied bytes.</returns>
        public static byte[] Bytes(object buffer)
        {
            Type readerType = Type("Windows.Storage.Streams.DataReader");
            object reader = readerType.GetMethod("FromBuffer").Invoke(null, new object[] { buffer });
            uint length = (uint)Type("Windows.Storage.Streams.IBuffer").GetProperty("Length").GetValue(buffer, null);
            byte[] bytes = new byte[length]; readerType.GetMethod("ReadBytes").Invoke(reader, new object[] { bytes });
            IDisposable disposable = reader as IDisposable; if (disposable != null) disposable.Dispose();
            return bytes;
        }

        /// <summary>Reads a runtime property.</summary>
        /// <param name="target">Runtime object.</param><param name="typeName">Runtime type name.</param><param name="propertyName">Property name.</param><returns>Property value.</returns>
        public static object Get(object target, string typeName, string propertyName) { return Type(typeName).GetProperty(propertyName).GetValue(target, null); }

        /// <summary>Invokes a runtime method.</summary>
        /// <param name="target">Runtime object.</param><param name="typeName">Runtime type name.</param><param name="methodName">Method name.</param><param name="args">Arguments.</param><returns>Method result.</returns>
        public static object Invoke(object target, string typeName, string methodName, params object[] args) { return Type(typeName).GetMethod(methodName).Invoke(target, args); }

        /// <summary>Appends a service UUID to an advertisement.</summary>
        /// <param name="advertisement">Advertisement object.</param><param name="uuid">Service UUID.</param>
        public static void AddServiceUuid(object advertisement, Guid uuid)
        {
            Type guidType = typeof(Guid);
            Type vectorType = Type("Windows.Foundation.Collections.IVector`1").MakeGenericType(guidType);
            object collection = Type("Windows.Devices.Bluetooth.Advertisement.BluetoothLEAdvertisement").GetProperty("ServiceUuids").GetValue(advertisement, null);
            vectorType.GetMethod("Append").Invoke(collection, new object[] { uuid });
        }

        /// <summary>Adds frame bytes as manufacturer-specific advertisement data.</summary>
        /// <param name="advertisement">Advertisement object.</param><param name="companyId">Company identifier.</param><param name="bytes">Frame bytes.</param>
        public static void AddManufacturerData(object advertisement, ushort companyId, byte[] bytes)
        {
            Type itemType = Type("Windows.Devices.Bluetooth.Advertisement.BluetoothLEManufacturerData");
            object item = Activator.CreateInstance(itemType);
            itemType.GetProperty("CompanyId").SetValue(item, companyId, null);
            itemType.GetProperty("Data").SetValue(item, Buffer(bytes), null);
            Type vectorType = Type("Windows.Foundation.Collections.IVector`1").MakeGenericType(itemType);
            object collection = Type("Windows.Devices.Bluetooth.Advertisement.BluetoothLEAdvertisement").GetProperty("ManufacturerData").GetValue(advertisement, null);
            vectorType.GetMethod("Append").Invoke(collection, new object[] { item });
        }

        /// <summary>Reads service UUID items from an advertisement.</summary>
        /// <param name="advertisement">Advertisement object.</param><returns>Service UUID values.</returns>
        public static Guid[] GetServiceUuids(object advertisement)
        {
            Type vectorType = Type("Windows.Foundation.Collections.IVector`1").MakeGenericType(typeof(Guid));
            object collection = Type("Windows.Devices.Bluetooth.Advertisement.BluetoothLEAdvertisement").GetProperty("ServiceUuids").GetValue(advertisement, null);
            uint count = (uint)vectorType.GetProperty("Size").GetValue(collection, null);
            Guid[] values = new Guid[count]; MethodInfo getAt = vectorType.GetMethod("GetAt");
            for (uint i = 0; i < count; i++) values[i] = (Guid)getAt.Invoke(collection, new object[] { i });
            return values;
        }
    }

    /// <summary>Publishes a repeating file transfer as service UUID advertisements.</summary>
    public sealed class Broadcaster : IDisposable
    {
        private readonly byte[] data;
        private readonly byte streamId;
        private readonly byte[][] codeBlocks;
        private readonly int blockCount;
        private readonly int codeCount;
        private readonly byte[] manifest;
        private readonly int interval;
        private volatile bool stopping;
        private string lastError;
        private Random random;
        private CancellationTokenSource cancellationTokenSource;

        /// <summary>Initializes the UUID broadcaster.</summary>
        /// <param name="path">File to broadcast.</param><param name="intervalMilliseconds">Delay between UUID advertisements.</param>
        public Broadcaster(string path, int intervalMilliseconds)
        {
            if (String.IsNullOrEmpty(path)) throw new ArgumentNullException("path");
            if (intervalMilliseconds < 20 || intervalMilliseconds > 10000) throw new ArgumentOutOfRangeException("intervalMilliseconds");
            data = File.ReadAllBytes(path); interval = intervalMilliseconds;
            byte[] rnd = new byte[1]; using (System.Security.Cryptography.RandomNumberGenerator generator = System.Security.Cryptography.RandomNumberGenerator.Create()) generator.GetBytes(rnd);
            streamId = (byte)((rnd[0] & 0xFE) | 0x01); // 0x01-0xFF, never 0x00
            blockCount = data.Length == 0 ? 0 : (data.Length + Protocol.BlockSize - 1) / Protocol.BlockSize;
            codeCount = blockCount == 0 ? 0 : Math.Max(blockCount, (int)(blockCount / Protocol.LdpcRate) + 1);
            byte[][] infoBlocks = new byte[blockCount][];
            for (int block = 0; block < blockCount; block++)
            {
                infoBlocks[block] = new byte[Protocol.BlockSize];
                int length = Math.Min(Protocol.BlockSize, data.Length - block * Protocol.BlockSize);
                Buffer.BlockCopy(data, block * Protocol.BlockSize, infoBlocks[block], 0, length);
            }
            if (codeCount > blockCount && blockCount > 0)
            {
                uint ldpcSeed = ((uint)streamId ^ 0x51F15E) & 0xFFFFFFFFu;
                LdpcCodec codec = new LdpcCodec(blockCount, codeCount, ldpcSeed);
                codeBlocks = codec.Encode(infoBlocks);
            }
            else
            {
                codeBlocks = infoBlocks;
            }
            manifest = Protocol.EncodeManifest(0, (uint)data.Length, (uint)streamId, Protocol.Crc32(data));
            random = new Random();
        }

        /// <summary>Reports a background publishing failure.</summary>
        public string LastError { get { return lastError; } }

        /// <summary>Identifier used by this broadcast.</summary>
        public byte StreamId { get { return streamId; } }
        /// <summary>Backward-compatible transfer identifier alias.</summary>
        public ushort TransferId { get { return streamId; } }

        /// <summary>Starts the background advertising loop.</summary>
        public void Start()
        {
            if (cancellationTokenSource != null) throw new InvalidOperationException("Broadcaster is already running.");
            stopping = false;
            cancellationTokenSource = new CancellationTokenSource();
            Task ignored = RunAsync(cancellationTokenSource.Token);
        }

        /// <summary>Stops broadcasting and cancels the advertising loop.</summary>
        public void Stop()
        {
            stopping = true;
            if (cancellationTokenSource != null)
            {
                cancellationTokenSource.Cancel();
                cancellationTokenSource.Dispose();
                cancellationTokenSource = null;
            }
        }

        /// <summary>Stops and releases the broadcaster.</summary>
        public void Dispose() { Stop(); }

        /// <summary>Publishes manifest and fountain symbols until stopped.</summary>
        private async Task RunAsync(CancellationToken token)
        {
            int symbolsSinceManifest = 128;
            while (!stopping && !token.IsCancellationRequested)
            {
                try
                {
                    if (codeCount == 0)
                    {
                        await PublishAsync(Protocol.EncodeManifestAsGuid(manifest));
                        await Task.Delay(interval, token);
                        continue;
                    }
                    if (symbolsSinceManifest >= 128)
                    {
                        symbolsSinceManifest = 0;
                        await PublishAsync(Protocol.EncodeManifestAsGuid(manifest));
                        await Task.Delay(interval, token);
                        continue;
                    }
                    ushort key = (ushort)random.Next(0, 65536);
                    byte[] payload = new byte[Protocol.BlockSize];
                    int[] indexes;
                    byte[] coeffs;
                    Protocol.GetSymbol(key, codeCount, out indexes, out coeffs);
                    foreach (int index in indexes)
                    {
                        byte c = coeffs[index];
                        for (int i = 0; i < payload.Length; i++)
                            payload[i] ^= (byte)(Protocol.GfMul(c, codeBlocks[index][i]));
                    }
                    await PublishAsync(Protocol.Encode(streamId, key, payload));
                    symbolsSinceManifest++;
                    await Task.Delay(interval, token);
                }
                catch (Exception error) { lastError = error.ToString(); stopping = true; }
            }
        }

        /// <summary>Starts a publisher for one manufacturer-data protocol frame.</summary>
        /// <param name="uuid">Frame bytes encoded as a UUID.</param>
        private static async Task PublishAsync(Guid uuid)
        {
            const string advertisementName = "Windows.Devices.Bluetooth.Advertisement.BluetoothLEAdvertisement";
            const string publisherName = "Windows.Devices.Bluetooth.Advertisement.BluetoothLEAdvertisementPublisher";
            string operation = "creating advertisement";
            object advertisement = null;
            object publisher = null;
            try
            {
                advertisement = WinRt.Create(advertisementName);
                operation = "adding manufacturer data for frame " + uuid.ToString();
                WinRt.AddManufacturerData(advertisement, 0xFFFF, uuid.ToByteArray());
                operation = "creating advertisement publisher";
                publisher = Activator.CreateInstance(WinRt.Type(publisherName), new object[] { advertisement });

                operation = "starting advertisement publisher";
                WinRt.Invoke(publisher, publisherName, "Start");

                // Non-blocking status wait (GUI-friendly: await Task.Delay instead of Thread.Sleep polling)
                DateTime deadline = DateTime.UtcNow.AddSeconds(3);
                while (DateTime.UtcNow < deadline)
                {
                    await Task.Delay(50);
                    string status = WinRt.Get(publisher, publisherName, "Status").ToString();
                    if (String.Equals(status, "Started", StringComparison.OrdinalIgnoreCase))
                    {
                        operation = "holding advertisement in started state";
                        await Task.Delay(20);
                        return;
                    }
                    if (String.Equals(status, "Aborted", StringComparison.OrdinalIgnoreCase))
                    {
                        throw new InvalidOperationException("BLE UUID advertisement publisher aborted.");
                    }
                }
                throw new TimeoutException("Timed out waiting for UUID advertisement startup.");
            }
            catch (Exception error)
            {
                throw new InvalidOperationException("UUID advertisement failed while " + operation + ".", error);
            }
            finally
            {
                if (publisher != null) try { WinRt.Invoke(publisher, publisherName, "Stop"); } catch (Exception) { }
                IDisposable disposable = publisher as IDisposable; if (disposable != null) disposable.Dispose();
                IDisposable adDisposable = advertisement as IDisposable; if (adDisposable != null) adDisposable.Dispose();
            }
        }
    }

    /// <summary>Collects, decodes, and reconstructs UUID advertisement file transfers.</summary>
    public sealed class Receiver : IDisposable
    {
        private sealed class Session
        {
            public uint Length;
            public uint BlockCount;
            public uint CodeCount;
            public uint Crc32;
public bool UseLdpc;
public LdpcCodec Codec;
public uint LdpcSeed;
public Dictionary<int, PivotEntry> Pivots = new Dictionary<int, PivotEntry>();
            public int Rank;
            public HashSet<ushort> Seen = new HashSet<ushort>();
            public DateTime LastSeen;
            public bool ManifestReceived;
            public List<Frame> Buffered = new List<Frame>();
        }

        private sealed class PivotEntry
        {
            public byte[] Coeffs;
            public byte[] Value;
        }

        private readonly object sync = new object();
        private readonly Dictionary<byte, Session> sessions = new Dictionary<byte, Session>();
        private readonly Dictionary<byte, DateTime> completedIds = new Dictionary<byte, DateTime>();
        private readonly Dictionary<byte, DateTime> rejectedIds = new Dictionary<byte, DateTime>();
        private readonly Queue<CompletedTransfer> completed = new Queue<CompletedTransfer>();
        private object watcher;
        private object token;
        private DateTime lastPrune = DateTime.MinValue;
        public event EventHandler<CompletedTransfer> TransferCompleted;
        private uint pendingLength;
        private uint pendingBlockCount;
        private uint pendingCrc32;
        private byte pendingTransferId;
        private bool pendingValid;
        private const int MaxBufferedSymbols = 1024;

        /// <summary>Starts active scanning for protocol advertisements.</summary>
        public void Start()
        {
            if (watcher != null) throw new InvalidOperationException("Receiver is already running.");
            const string watcherName = "Windows.Devices.Bluetooth.Advertisement.BluetoothLEAdvertisementWatcher";
            Type watcherType = WinRt.Type(watcherName); watcher = Activator.CreateInstance(watcherType);
            Type scanningModeType = WinRt.Type("Windows.Devices.Bluetooth.Advertisement.BluetoothLEScanningMode");
            watcherType.GetProperty("ScanningMode").SetValue(watcher, Enum.Parse(scanningModeType, "Active"), null);
            EventInfo received = watcherType.GetEvent("Received");
            MethodInfo handlerMethod = typeof(Receiver).GetMethod("OnReceived", BindingFlags.Instance | BindingFlags.NonPublic);
            Type handlerType = received.EventHandlerType; ParameterInfo[] parameters = handlerType.GetMethod("Invoke").GetParameters();
            ParameterExpression sender = Expression.Parameter(parameters[0].ParameterType, "sender");
            ParameterExpression args = Expression.Parameter(parameters[1].ParameterType, "args");
            MethodCallExpression call = Expression.Call(Expression.Constant(this), handlerMethod, Expression.Convert(sender, typeof(object)), Expression.Convert(args, typeof(object)));
            Delegate handler = Expression.Lambda(handlerType, call, sender, args).Compile();
            token = watcherType.GetMethod("add_Received").Invoke(watcher, new object[] { handler });
            WinRt.Invoke(watcher, watcherName, "Start");
            Console.WriteLine("Active BLE scanning started.");
        }

        /// <summary>Stops scanning and discards incomplete transfers.</summary>
        public void Stop()
        {
            if (watcher != null)
            {
                const string watcherName = "Windows.Devices.Bluetooth.Advertisement.BluetoothLEAdvertisementWatcher";
                WinRt.Invoke(watcher, watcherName, "Stop");
                WinRt.Type(watcherName).GetMethod("remove_Received").Invoke(watcher, new object[] { token });
                IDisposable disposable = watcher as IDisposable; if (disposable != null) disposable.Dispose();
                watcher = null; token = null;
            }
            lock (sync) { sessions.Clear(); completedIds.Clear(); rejectedIds.Clear(); completed.Clear(); }
        }

        /// <summary>Retrieves one reconstructed transfer.</summary>
        /// <param name="transfer">Completed transfer.</param><returns>True if a transfer was available.</returns>
        public bool TryDequeue(out CompletedTransfer transfer)
        {
            lock (sync)
            {
                if (completed.Count == 0) { transfer = null; return false; }
                transfer = completed.Dequeue(); return true;
            }
        }

        /// <summary>Returns progress snapshots for transfers with validated manifests.</summary>
        /// <returns>Current transfer progress snapshots.</returns>
        public TransferProgress[] GetProgress()
        {
            lock (sync)
            {
                List<TransferProgress> values = new List<TransferProgress>();
                foreach (KeyValuePair<byte, Session> pair in sessions)
                {
                    Session session = pair.Value;
                    if (!session.ManifestReceived) continue;
                    TransferProgress progress = new TransferProgress();
                    progress.StreamId = pair.Key;
                    progress.Rank = session.Rank;
                    progress.TotalBlocks = session.CodeCount;
                    progress.Percentage = session.CodeCount == 0 ? 0 : (int)((long)session.Rank * 100L / session.CodeCount);
                    if (progress.Percentage > 99) progress.Percentage = 99;
                    values.Add(progress);
                }
                return values.ToArray();
            }
        }

        /// <summary>Stops the watcher and releases resources.</summary>
        public void Dispose() { Stop(); }

        /// <summary>Processes UUIDs from a received BLE advertisement.</summary>
        /// <param name="sender">Event sender.</param><param name="args">Advertisement event arguments.</param>
        private void OnReceived(object sender, object args)
        {
            string argsType = "Windows.Devices.Bluetooth.Advertisement.BluetoothLEAdvertisementReceivedEventArgs";
            object advertisement = WinRt.Get(args, argsType, "Advertisement");
            Guid[] uuids = WinRt.GetServiceUuids(advertisement);
            foreach (Guid uuid in uuids)
            {
                Frame frame = Protocol.Decode(uuid); if (frame == null) continue;
                lock (sync) Process(frame);
            }
            object manufacturerItems = WinRt.Get(advertisement, "Windows.Devices.Bluetooth.Advertisement.BluetoothLEAdvertisement", "ManufacturerData");
            foreach (object item in (IEnumerable)manufacturerItems)
            {
                if (Convert.ToUInt16(WinRt.Get(item, "Windows.Devices.Bluetooth.Advertisement.BluetoothLEManufacturerData", "CompanyId")) != 0xFFFF) continue;
                byte[] bytes = WinRt.Bytes(WinRt.Get(item, "Windows.Devices.Bluetooth.Advertisement.BluetoothLEManufacturerData", "Data"));
                if (bytes.Length != Protocol.FrameSize) continue;
                Guid uuid = new Guid(bytes); Frame frame = Protocol.Decode(uuid);
                if (frame != null)
                {
                    lock (sync) Process(frame);
                }
            }
        }

        /// <summary>Updates one session and queues completed data.</summary>
        /// <param name="frame">Decoded protocol frame.</param>
        private void Process(Frame frame)
        {
            Prune();
            if (completedIds.ContainsKey(frame.StreamId) || rejectedIds.ContainsKey(frame.StreamId)) return;
            Session session;
            if (!sessions.TryGetValue(frame.StreamId, out session)) { session = new Session(); sessions.Add(frame.StreamId, session); }
            session.LastSeen = DateTime.UtcNow;

            if (frame.StreamId == Protocol.ManifestStreamId)
            {
                uint length, transferId;
                byte[] wire = new byte[Protocol.FrameSize];
                wire[0] = frame.StreamId;
                wire[1] = (byte)frame.Key;
                wire[2] = (byte)(frame.Key >> 8);
                if (frame.Payload.Length > 0) Array.Copy(frame.Payload, 0, wire, Protocol.HeaderSize, frame.Payload.Length);
                try { Protocol.DecodeManifest(wire, frame.StreamId, out length, out transferId, out pendingCrc32); }
                catch (Exception) { return; }
                pendingLength = length;
                pendingBlockCount = (uint)((length + Protocol.BlockSize - 1) / Protocol.BlockSize);
                if (length == 0) pendingBlockCount = 0;
                pendingTransferId = (byte)transferId;
                pendingValid = true;
                if (length == 0)
                {
                    if (Protocol.Crc32(new byte[0]) != pendingCrc32) { Reject(pendingTransferId); return; }
                    Complete(pendingTransferId, null, new byte[0]);
                    return;
                }
                AttachPendingToBuffered();
                return;
            }

            if (!session.ManifestReceived)
            {
                if (pendingValid && pendingTransferId == frame.StreamId)
                {
                    session.Length = pendingLength;
                    session.BlockCount = pendingBlockCount;
                    session.CodeCount = (uint)CalcCodeCount((int)pendingBlockCount);
                    session.Crc32 = pendingCrc32;
session.UseLdpc = true;
session.LdpcSeed = ((uint)pendingTransferId ^ 0x51F15E) & 0xFFFFFFFFu;
if (session.CodeCount > session.BlockCount && session.BlockCount > 0)
    session.Codec = new LdpcCodec((int)session.BlockCount, (int)session.CodeCount, session.LdpcSeed);
                    List<Frame> buffered = new List<Frame>(session.Buffered);
                    session.Buffered.Clear();
                    foreach (Frame bufferedFrame in buffered) AddSymbol(bufferedFrame, session);
                    Console.WriteLine("BLE reception started. Transfer {0:X2}.", frame.StreamId);
                }
                else
                {
                    if (session.Buffered.Count >= MaxBufferedSymbols) session.Buffered.RemoveAt(0);
                    session.Buffered.Add(frame);
                    return;
                }
            }
            AddSymbol(frame, session);
        }

        /// <summary>Attaches the pending manifest to its matching transfer session and replays buffered symbols.</summary>
        private void AttachPendingToBuffered()
        {
            if (!pendingValid) return;
            Session s;
            if (!sessions.TryGetValue(pendingTransferId, out s))
            {
                s = new Session();
                s.Length = pendingLength;
                s.BlockCount = pendingBlockCount;
                s.CodeCount = (uint)CalcCodeCount((int)pendingBlockCount);
                s.Crc32 = pendingCrc32;
s.UseLdpc = true;
s.LdpcSeed = ((uint)pendingTransferId ^ 0x51F15E) & 0xFFFFFFFFu;
if (s.CodeCount > s.BlockCount && s.BlockCount > 0)
    s.Codec = new LdpcCodec((int)s.BlockCount, (int)s.CodeCount, s.LdpcSeed);
s.ManifestReceived = true;
                s.LastSeen = DateTime.UtcNow;
                sessions[pendingTransferId] = s;
                Console.WriteLine("BLE reception started. Transfer {0:X2}.", pendingTransferId);
                pendingValid = false;
                return;
            }
            if (s.ManifestReceived) { pendingValid = false; return; }
            s.Length = pendingLength;
            s.BlockCount = pendingBlockCount;
            s.CodeCount = (uint)CalcCodeCount((int)pendingBlockCount);
            s.Crc32 = pendingCrc32;
s.UseLdpc = true;
s.LdpcSeed = ((uint)pendingTransferId ^ 0x51F15E) & 0xFFFFFFFFu;
if (s.CodeCount > s.BlockCount && s.BlockCount > 0)
    s.Codec = new LdpcCodec((int)s.BlockCount, (int)s.CodeCount, s.LdpcSeed);
s.ManifestReceived = true;
            List<Frame> buffered = new List<Frame>(s.Buffered);
            s.Buffered.Clear();
            foreach (Frame bufferedFrame in buffered) AddSymbol(bufferedFrame, s);
            Console.WriteLine("BLE reception started. Transfer {0:X2}.", pendingTransferId);
            pendingValid = false;
        }

        /// <summary>Calculates the LDPC codeword block count from the information block count using Protocol.LdpcRate.</summary>
        /// <param name="blockCount">Number of information blocks.</param><returns>Codeword block count.</returns>
        private int CalcCodeCount(int blockCount)
        {
            if (blockCount <= 0) return 0;
            return Math.Max(blockCount, (int)(blockCount / Protocol.LdpcRate) + 1);
        }

        /// <summary>Adds an encoded fountain symbol to a session.</summary>
        /// <param name="frame">Received symbol frame.</param><param name="session">Transfer state.</param>
        private void AddSymbol(Frame frame, Session session)
        {
            if (session.Seen.Contains(frame.Key)) return;
            session.Seen.Add(frame.Key);
            int count = (int)session.CodeCount;
            int size = Protocol.BlockSize;
            if (count == 0) return;
            int[] indexes;
            byte[] coeffs;
            Protocol.GetSymbol(frame.Key, count, out indexes, out coeffs);
            byte[] row = new byte[count];
            for (int i = 0; i < indexes.Length; i++) row[indexes[i]] = coeffs[indexes[i]];
            byte[] value = (byte[])frame.Payload.Clone();
            foreach (KeyValuePair<int, PivotEntry> pivot in session.Pivots)
            {
                int col = pivot.Key;
                PivotEntry pe = pivot.Value;
                byte factor = row[col];
                if (factor == 0) continue;
                for (int c = 0; c < count; c++)
                {
                    if (pe.Coeffs[c] != 0) row[c] ^= Protocol.GfMul(factor, pe.Coeffs[c]);
                }
                for (int b = 0; b < size; b++) value[b] ^= Protocol.GfMul(factor, pe.Value[b]);
            }
            int newCol = -1;
            for (int c = 0; c < count; c++) if (row[c] != 0) { newCol = c; break; }
            if (newCol < 0) return;
            byte inv = Protocol.GfInv(row[newCol]);
            for (int c = newCol; c < count; c++) row[c] = Protocol.GfMul(row[c], inv);
            for (int b = 0; b < size; b++) value[b] = Protocol.GfMul(value[b], inv);
            foreach (KeyValuePair<int, PivotEntry> pivot in session.Pivots)
            {
                PivotEntry pe = pivot.Value;
                byte factor = pe.Coeffs[newCol];
                if (factor == 0) continue;
                for (int c = 0; c < count; c++)
                {
                    if (c == newCol) continue;
                    pe.Coeffs[c] ^= Protocol.GfMul(factor, row[c]);
                }
                for (int b = 0; b < size; b++) pe.Value[b] ^= Protocol.GfMul(factor, value[b]);
                pe.Coeffs[newCol] = 0;
            }
            session.Pivots[newCol] = new PivotEntry { Coeffs = row, Value = value };
            session.Rank = session.Pivots.Count;
            int blockCount = (int)session.BlockCount;
            bool allSourcePresent = true;
            for (int col = 0; col < blockCount; col++)
            {
                if (!session.Pivots.ContainsKey(col)) { allSourcePresent = false; break; }
            }
            if (allSourcePresent)
            {
                byte[] earlyData = new byte[session.Length];
                for (int col = 0; col < blockCount; col++)
                {
                    byte[] src = session.Pivots[col].Value;
                    int at = col * size;
                    int length = Math.Min(size, (int)session.Length - at);
                    if (length > 0) Buffer.BlockCopy(src, 0, earlyData, at, length);
                }
                if (session.Crc32 != 0 && Protocol.Crc32(earlyData) != session.Crc32)
                {
                    if (session.Rank < count) return;
                    Reject(frame.StreamId);
                    return;
                }
                Complete(frame.StreamId, session, earlyData);
                sessions.Remove(frame.StreamId);
                return;
            }
            if (session.Rank < blockCount) return;
            byte[] data;
            if (session.UseLdpc)
            {
                Dictionary<int, byte[]> known = new Dictionary<int, byte[]>();
                foreach (KeyValuePair<int, PivotEntry> p in session.Pivots) known[p.Key] = p.Value.Value;
                List<int> missingSource = new List<int>();
                for (int col = 0; col < blockCount; col++) if (!session.Pivots.ContainsKey(col)) missingSource.Add(col);
                Dictionary<int, byte[]> recovered = null;
                if (missingSource.Count > 0)
                {
                    if (session.Codec == null) return;
                    recovered = session.Codec.RecoverSource(known, missingSource);
                    if (recovered == null)
                    {
                        List<int> erased = new List<int>();
                        for (int i = 0; i < count; i++) if (!session.Pivots.ContainsKey(i)) erased.Add(i);
                        recovered = session.Codec.Decode(known, erased);
                    }
                    if (recovered == null) return;
                }
                data = new byte[session.Length];
                for (int col = 0; col < blockCount; col++)
                {
                    byte[] src = null;
                    if (session.Pivots.ContainsKey(col)) src = session.Pivots[col].Value;
                    else if (recovered != null && recovered.ContainsKey(col)) src = recovered[col];
                    else return;
                    int at = col * size;
                    int length = Math.Min(size, (int)session.Length - at);
                    if (length > 0) Buffer.BlockCopy(src, 0, data, at, length);
                }
            }
            else
            {
                if (session.Rank < count) return;
                data = ExtractSolution(session);
            }
            if (session.Crc32 != 0 && Protocol.Crc32(data) != session.Crc32)
            {
                if (session.Rank < count) return;
                Reject(frame.StreamId);
                return;
            }
            Complete(frame.StreamId, session, data);
            sessions.Remove(frame.StreamId);
        }

        /// <summary>Builds the file from the reduced pivot rows once full rank is reached.</summary>
        /// <param name="session">Transfer state with a complete pivot set.</param>
        /// <returns>Reconstructed file bytes.</returns>
        private byte[] ExtractSolution(Session session)
        {
            int count = (int)session.BlockCount;
            int size = Protocol.BlockSize;
            byte[] data = new byte[session.Length];
            foreach (KeyValuePair<int, PivotEntry> pivot in session.Pivots)
            {
                int col = pivot.Key;
                if (col < 0 || col >= count) continue;
                int at = col * size;
                int length = Math.Min(size, (int)session.Length - at);
                if (length > 0) Buffer.BlockCopy(pivot.Value.Value, 0, data, at, length);
            }
            return data;
        }

        /// <summary>Extracts the full LDPC codeword from pivot rows (all code_count blocks).</summary>
        /// <param name="session">Transfer state with a complete pivot set.</param>
        /// <returns>Codeword bytes (code_count * BlockSize).</returns>
        private byte[] ExtractCodeword(Session session)
        {
            int count = (int)session.CodeCount;
            int size = Protocol.BlockSize;
            byte[] data = new byte[count * size];
            foreach (KeyValuePair<int, PivotEntry> pivot in session.Pivots)
            {
                int col = pivot.Key;
                if (col < 0 || col >= count) continue;
                int at = col * size;
                Buffer.BlockCopy(pivot.Value.Value, 0, data, at, size);
            }
            return data;
        }

        /// <summary>Computes the symmetric difference of two variable sets.</summary>
        /// <param name="target">Variable set to update.</param><param name="source">Variables to XOR into the target.</param>
        private static void XorVariables(HashSet<int> target, HashSet<int> source)
        {
            foreach (int variable in source) if (!target.Add(variable)) target.Remove(variable);
        }

        /// <summary>Queues reconstructed transfer bytes.</summary>
        /// <param name="streamId">Stream identifier.</param>
        /// <param name="session">Transfer state.</param><param name="data">Reconstructed file data.</param>
        private void Complete(byte streamId, Session session, byte[] data)
        {
            CompletedTransfer transfer = new CompletedTransfer(); transfer.StreamId = streamId; transfer.Data = data; completed.Enqueue(transfer);
            completedIds[streamId] = DateTime.UtcNow.AddMinutes(10);
            EventHandler<CompletedTransfer> handler = TransferCompleted;
            if (handler != null) handler(this, transfer);
        }

        /// <summary>Rejects a transfer whose CRC32 did not match the manifest.</summary>
        /// <param name="streamId">Stream identifier.</param>
        private void Reject(byte streamId)
        {
            sessions.Remove(streamId);
            rejectedIds[streamId] = DateTime.UtcNow.AddMinutes(10);
        }

        /// <summary>Expires inactive sessions and completed-transfer suppression entries.</summary>
        private void Prune()
        {
            DateTime now = DateTime.UtcNow;
            if (now - lastPrune < TimeSpan.FromSeconds(1)) return;
            lastPrune = now;
            List<byte> expired = new List<byte>();
            foreach (KeyValuePair<byte, Session> pair in sessions)
                if (now - pair.Value.LastSeen > TimeSpan.FromMinutes(10)) expired.Add(pair.Key);
            foreach (byte id in expired) sessions.Remove(id);
            expired.Clear();
            foreach (KeyValuePair<byte, DateTime> pair in completedIds)
                if (pair.Value <= now) expired.Add(pair.Key);
            foreach (byte id in expired) completedIds.Remove(id);
            expired.Clear();
            foreach (KeyValuePair<byte, DateTime> pair in rejectedIds)
                if (pair.Value <= now) expired.Add(pair.Key);
            foreach (byte id in expired) rejectedIds.Remove(id);
        }
    }
}
