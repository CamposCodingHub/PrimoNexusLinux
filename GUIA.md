# Guia completo de instalação e uso - HYTE Control para Linux

Este guia mostra como instalar, configurar e usar o projeto HYTE Control em sistemas Linux para controlar o HYTE THICC Q60 e monitorar sensores do PC.

## 1. Requisitos

Antes de começar, certifique-se de que o seu sistema possui:

- Python 3.9+
- OpenRGB instalado
- utilitário sensors (pacote lm_sensors)
- permissões para acessar dispositivos USB/HID

## 2. Instalação no Linux

### Arch Linux / Manjaro

```bash
sudo pacman -Syu
sudo pacman -S python openrgb lm_sensors
```

### Ubuntu / Debian

```bash
sudo apt update
sudo apt install python3 openrgb lm-sensors
```

### Fedora

```bash
sudo dnf install python3 openrgb lm_sensors
```

## 3. Preparar o ambiente

Entre na pasta do projeto:

```bash
cd ~/Projetos/hyte-control
```

Opcionalmente, crie um ambiente virtual:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

## 4. Como usar

### 4.1 Listar dispositivos compatíveis

```bash
python3 app.py list
```

### 4.1.1 Detectar RGB, fans e telas

```bash
python3 app.py scan
```

Esse comando mostra dispositivos RGB, modos suportados, zonas, fans PWM e a situação atual das telas/LCD.

### 4.1.2 Listar e capturar todas as telas

```bash
python3 app.py screens
python3 app.py screen-capture
```

As imagens PNG são gravadas em `screens/`. Em Wayland, instale `grim`; em GNOME/X11 também funcionam `gnome-screenshot`, `scrot` ou ImageMagick (`import`). Quando GTK estiver disponível, o programa também tenta a captura nativa em sessões X11. A captura deve ser executada dentro da sessão gráfica do usuário.

Se o dispositivo expuser a tela via ADB, o projeto também a detecta automaticamente e usa `adb exec-out screencap` para salvar uma captura independente.

### 4.1.3 Criar um painel personalizado

```bash
python3 app.py screen-theme --title "Meu PC" --background 10131A --accent 00AAFF --width 480 --height 480
```

O comando gera um SVG leve e escalável em `screens/`, pronto para usar como imagem de fundo, fonte de streaming ou para converter/enviar por uma ferramenta que suporte o LCD. A aba **Telas** da interface gráfica oferece os mesmos controles.

### 4.2 Definir uma cor fixa

```bash
python3 app.py set --device "HYTE THICC Q60" --color FF0000 --brightness 80
```

### 4.3 Aplicar efeito

```bash
python3 app.py effect --device "HYTE THICC Q60" breathing --color 00FF00 --speed 50 --brightness 70
```

### 4.4 Ver sensores do sistema

```bash
python3 app.py sensors
```

### 4.4.1 Listar e controlar fans PWM

```bash
python3 app.py fans
python3 app.py fan-set --pwm /sys/class/hwmon/hwmon3/pwm2 --value 128
```

Em muitos sistemas, gravar no PWM exige permissões elevadas.

### 4.5 Aplicar um perfil explícito

```bash
python3 app.py profile jogo
python3 app.py profile filme
python3 app.py profile silencio
```

### 4.6 Monitorar temperatura e aplicar perfil automaticamente

```bash
python3 app.py monitor --once
```

Para monitoramento contínuo:

```bash
python3 app.py monitor --interval 5
```

## 5. Perfis automáticos

O programa usa um arquivo chamado config.json com perfis por temperatura. Exemplo:

```json
{
  "device": "HYTE THICC Q60",
  "profiles": {
    "cool": {"color": "0000FF", "brightness": 40, "mode": "static"},
    "balanced": {"color": "00FF00", "brightness": 70, "mode": "breathing"},
    "hot": {"color": "FF0000", "brightness": 100, "mode": "rainbow"}
  },
  "thresholds": {"cool": 45, "balanced": 65, "hot": 80}
}
```

Você pode ajustar essas temperaturas e cores conforme quiser.

## 6. Rodar automaticamente no boot

Para instalar o serviço systemd:

```bash
python3 app.py install-service
```

Isso cria um serviço no seu usuário e o habilita para iniciar no boot.

## 7. Interface gráfica simples

Para abrir a interface:

```bash
python3 gui.py
```

Ela mostra abas para visão geral, RGB, fans e telas. A interface permite atualizar a detecção, aplicar RGB por dispositivo, aplicar RGB em todos os dispositivos compatíveis e ajustar PWM de fans expostas pelo Linux.

Para testar a abertura da janela e os botões com backend simulado:

```bash
python3 gui.py --self-test
```

## 8. Observações importantes

Para iniciar no login do Linux, crie um atalho ou serviço systemd. Exemplo simples:

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/hyte-control.service <<'EOF'
[Unit]
Description=HYTE Control monitor
After=network.target

[Service]
ExecStart=/home/SEU_USUARIO/Projetos/hyte-control/app.py monitor --interval 5
WorkingDirectory=/home/SEU_USUARIO/Projetos/hyte-control
Restart=always

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now hyte-control.service
```

Substitua SEU_USUARIO pelo seu nome de usuário.

## 7. Observações importantes

- O controle real depende do backend do OpenRGB e da compatibilidade do seu hardware com o sistema.
- Se o comando não funcionar, teste primeiro:

```bash
sensors
openrgb --list-devices
python3 app.py scan
```

- Para controlar ventiladores, você pode combinar este projeto com ferramentas como liquidctl, dependendo do seu cooler e da compatibilidade do seu hardware.
- O comando `python3 app.py fan-set --pwm CAMINHO --value VALOR` grava em canais PWM do Linux. Em muitos sistemas isso exige root/permissões adequadas.
- A tela LCD do HYTE THICC Q60 não é exposta pelo OpenRGB como monitor ou display configurável. O projeto agora captura todas as telas disponíveis e cria conteúdo personalizado, mas o envio direto ao LCD ainda depende de protocolo/API público ou engenharia reversa da comunicação USB.

## 9. Resumo rápido

```bash
cd ~/Projetos/hyte-control
python3 app.py list
python3 app.py scan
python3 app.py screens
python3 app.py screen-capture
python3 app.py screen-theme --title "Meu PC"
python3 app.py sensors
python3 app.py monitor --once
python3 gui.py
```
