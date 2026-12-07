# iOS

Requer macOS + Xcode.

1. Abra `BIERPFLEX.xcodeproj` diretamente no Xcode.
2. Selecione seu Team em Signing & Capabilities.
3. Execute no iPhone/simulador.
4. Para App Store, use Product > Archive > Distribute App.

Se uma versão futura do Xcode exigir regenerar o projeto, existe também `project.yml`; instale XcodeGen (`brew install xcodegen`) e execute `GERAR_PROJETO_IOS.command`.

A URL de produção está em `BIERPFLEX/AppDelegate.swift`.
