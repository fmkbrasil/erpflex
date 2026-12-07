# BI ERPFLEX — Android e iOS

Este diretório contém clientes móveis que usam o mesmo backend publicado no Railway. Não existe banco local de produção e nenhuma credencial ERPFlex é empacotada no app.

## URL de produção
A URL padrão é `https://erpflex-production.up.railway.app`. Antes de publicar nas lojas, altere `APP_URL` nos projetos Android/iOS se o domínio mudar.

## PWA (instalação imediata)
Após publicar a V1.3.93 no Railway:
- Android/Chrome: abra o sistema > menu > **Instalar app**.
- iPhone/Safari: Compartilhar > **Adicionar à Tela de Início**.

O PWA não guarda páginas financeiras, HTML autenticado nem respostas de API offline; apenas CSS/JS/ícones estáticos.

## Android
Abra `mobile/android` no Android Studio. Aguarde o Gradle Sync, selecione um dispositivo e execute. Para loja, gere **AAB assinado** em Build > Generate Signed App Bundle.

Pacote padrão: `com.lebanonmarketcenter.bierpflex`. Altere antes da publicação se necessário.

## iOS
Abra `mobile/ios/BIERPFLEX.xcodeproj` em um Mac com Xcode. Se o projeto pré-gerado não abrir em uma versão futura do Xcode, use `project.yml` com XcodeGen para regenerá-lo. Selecione seu Team em Signing & Capabilities e execute em iPhone/simulador. Para App Store, Archive > Distribute App.

Bundle ID padrão: `com.lebanonmarketcenter.bierpflex`.

## Recursos móveis preservados
- Login e perfis da plataforma
- BI, faturamento, financeiro, compras e logística
- Portal do motorista
- Upload de arquivos/fotos
- Câmera
- Geolocalização voluntária
- Maps/Waze e links externos abertos no app correspondente

## Observação
Os binários finais (APK/AAB e IPA) precisam ser compilados e assinados com as contas/chaves da empresa. iOS exige macOS/Xcode para assinatura e publicação.
