using System;
using System.Collections.Generic;
using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;

namespace Sts2Inspector;

internal static class IlHelper
{
    public static string GetTypeName(MetadataReader md, TypeDefinition typeDef)
    {
        string name = md.GetString(typeDef.Name);
        if (typeDef.IsNested)
        {
            var declaring = md.GetTypeDefinition(typeDef.GetDeclaringType());
            return $"{GetTypeName(md, declaring)}+{name}";
        }
        string ns = md.GetString(typeDef.Namespace);
        return string.IsNullOrEmpty(ns) ? name : $"{ns}.{name}";
    }

    public static string FormatTypeRef(MetadataReader md, TypeReferenceHandle handle)
    {
        var tr = md.GetTypeReference(handle);
        string name = md.GetString(tr.Name);
        if (tr.ResolutionScope.Kind == HandleKind.TypeReference)
        {
            return $"{FormatTypeRef(md, (TypeReferenceHandle)tr.ResolutionScope)}+{name}";
        }
        string ns = md.GetString(tr.Namespace);
        return string.IsNullOrEmpty(ns) ? name : $"{ns}.{name}";
    }

    public static string ResolveTokenName(MetadataReader md, int token)
    {
        try
        {
            var handle = MetadataTokens.EntityHandle(token);
            switch (handle.Kind)
            {
                case HandleKind.MethodDefinition:
                {
                    var m = md.GetMethodDefinition((MethodDefinitionHandle)handle);
                    var t = md.GetTypeDefinition(m.GetDeclaringType());
                    return $"{GetTypeName(md, t)}::{md.GetString(m.Name)}";
                }
                case HandleKind.FieldDefinition:
                {
                    var f = md.GetFieldDefinition((FieldDefinitionHandle)handle);
                    var t = md.GetTypeDefinition(f.GetDeclaringType());
                    return $"{GetTypeName(md, t)}::{md.GetString(f.Name)}";
                }
                case HandleKind.MemberReference:
                {
                    var mr = md.GetMemberReference((MemberReferenceHandle)handle);
                    string parent = mr.Parent.Kind switch
                    {
                        HandleKind.TypeReference => FormatTypeRef(md, (TypeReferenceHandle)mr.Parent),
                        HandleKind.TypeDefinition => GetTypeName(md, md.GetTypeDefinition((TypeDefinitionHandle)mr.Parent)),
                        HandleKind.TypeSpecification => "<TypeSpec>",
                        _ => mr.Parent.Kind.ToString()
                    };
                    return $"{parent}::{md.GetString(mr.Name)}";
                }
                case HandleKind.MethodSpecification:
                {
                    var ms = md.GetMethodSpecification((MethodSpecificationHandle)handle);
                    return ResolveTokenName(md, MetadataTokens.GetToken(ms.Method));
                }
                case HandleKind.TypeDefinition:
                    return GetTypeName(md, md.GetTypeDefinition((TypeDefinitionHandle)handle));
                case HandleKind.TypeReference:
                    return FormatTypeRef(md, (TypeReferenceHandle)handle);
                default:
                    return "";
            }
        }
        catch
        {
            return "";
        }
    }

    public static IEnumerable<int> ScanIlTokens(byte[] il, byte? opcodeFilter)
    {
        int i = 0;
        while (i < il.Length)
        {
            byte op = il[i++];
            if (op == 0xFE)
            {
                if (i >= il.Length) yield break;
                byte op2 = il[i++];
                int size2 = op2 switch
                {
                    0x06 or 0x07 or 0x15 or 0x16 or 0x1C => 4, // ldftn, ldvirtftn, initobj, constrained, sizeof
                    0x09 or 0x0A or 0x0B or 0x0C or 0x0D or 0x0E => 2,
                    0x12 or 0x19 => 1, // unaligned., no.
                    _ => 0
                };
                if (size2 == 4 && i + 4 <= il.Length)
                {
                    if (opcodeFilter == null)
                        yield return BitConverter.ToInt32(il, i);
                }
                i += size2;
                continue;
            }

            if (op == 0x45) // switch
            {
                if (i + 4 > il.Length) yield break;
                uint count = BitConverter.ToUInt32(il, i);
                long skip = 4L + (long)count * 4L;
                if (skip > il.Length - i) yield break;
                i += (int)skip;
                continue;
            }

            int operandSize = GetSingleByteOperandSize(op);
            if (operandSize == 4 && IsTokenOpcode(op) && i + 4 <= il.Length)
            {
                if (opcodeFilter == null || opcodeFilter.Value == op)
                    yield return BitConverter.ToInt32(il, i);
            }
            i += operandSize;
        }
    }

    public static IEnumerable<int> ScanCallTokens(byte[] il)
    {
        int i = 0;
        while (i < il.Length)
        {
            byte op = il[i++];
            if (op == 0xFE)
            {
                if (i >= il.Length) yield break;
                byte op2 = il[i++];
                int size2 = op2 switch
                {
                    0x06 or 0x07 or 0x15 or 0x16 or 0x1C => 4,
                    0x09 or 0x0A or 0x0B or 0x0C or 0x0D or 0x0E => 2,
                    0x12 or 0x19 => 1, // unaligned., no.
                    _ => 0
                };
                // ldftn (0x06), ldvirtftn (0x07)
                if ((op2 is 0x06 or 0x07) && i + 4 <= il.Length)
                {
                    yield return BitConverter.ToInt32(il, i);
                }
                i += size2;
                continue;
            }

            if (op == 0x45) // switch
            {
                if (i + 4 > il.Length) yield break;
                uint count = BitConverter.ToUInt32(il, i);
                long skip = 4L + (long)count * 4L;
                if (skip > il.Length - i) yield break;
                i += (int)skip;
                continue;
            }

            int operandSize = GetSingleByteOperandSize(op);
            // jmp (0x27), call (0x28), callvirt (0x6F), newobj (0x73)
            if (operandSize == 4 && (op is 0x27 or 0x28 or 0x6F or 0x73) && i + 4 <= il.Length)
            {
                yield return BitConverter.ToInt32(il, i);
            }
            i += operandSize;
        }
    }

    private static bool IsTokenOpcode(byte op) => op is
        0x27 or 0x28 or 0x29 or 0x6F or 0x70 or 0x71 or 0x72 or 0x73 or 0x74 or 0x75 or
        0x79 or 0x7B or 0x7C or 0x7D or 0x7E or 0x7F or 0x80 or 0x81 or 0x8C or
        0x8D or 0x8F or 0xA3 or 0xA4 or 0xA5 or 0xC2 or 0xC6 or 0xD0;

    private static int GetSingleByteOperandSize(byte op) => op switch
    {
        0x0E or 0x0F or 0x10 or 0x11 or 0x12 or 0x13 or 0x1F or
        0x2B or 0x2C or 0x2D or 0x2E or 0x2F or 0x30 or 0x31 or 0x32 or 0x33 or 0x34 or 0x35 or 0x36 or 0x37 or
        0xDE => 1,

        0x20 or 0x22 or 0x27 or 0x28 or 0x29 or
        0x38 or 0x39 or 0x3A or 0x3B or 0x3C or 0x3D or 0x3E or 0x3F or 0x40 or 0x41 or 0x42 or 0x43 or 0x44 or
        0x6F or 0x70 or 0x71 or 0x72 or 0x73 or 0x74 or 0x75 or 0x79 or 0x7B or 0x7C or 0x7D or 0x7E or 0x7F or 0x80 or 0x81 or
        0x8C or 0x8D or 0x8F or 0xA3 or 0xA4 or 0xA5 or 0xC2 or 0xC6 or 0xD0 or 0xDD => 4,

        0x21 or 0x23 => 8,

        _ => 0
    };
}
