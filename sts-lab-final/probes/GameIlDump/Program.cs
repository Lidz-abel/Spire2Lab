using Mono.Cecil;
using var module = ModuleDefinition.ReadModule(args[0]);
if (args.Length > 1 && args[1] == "--surface")
{
    foreach (var type in module.Types.Where(t => args.Skip(2).Any(n => t.FullName.Contains(n))))
    {
        Console.WriteLine($"TYPE {type.FullName} : {type.BaseType}");
        foreach (var field in type.Fields) Console.WriteLine($"  FIELD {field.Attributes} {field.FullName}");
        foreach (var prop in type.Properties) Console.WriteLine($"  PROPERTY {prop.FullName}");
        foreach (var method in type.Methods) Console.WriteLine($"  METHOD {method.Attributes} {method.FullName}");
    }
    return;
}
foreach (var name in args.Skip(1))
{
    var type = module.Types.Single(t => t.FullName == name);
    Dump(type);
}
static void Dump(TypeDefinition type)
{
    foreach (var method in type.Methods.Where(m => m.HasBody))
    {
        Console.WriteLine(method.FullName);
        foreach (var instruction in method.Body.Instructions) Console.WriteLine(instruction);
    }
    foreach (var child in type.NestedTypes) Dump(child);
}
