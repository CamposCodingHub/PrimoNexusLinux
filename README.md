# HYTE Control

Este projeto reúne um controlador para o HYTE THICC Q60 e um monitor de sensores para Linux. Ele pode:

- aplicar cores e efeitos RGB via OpenRGB;
- detectar automaticamente dispositivos RGB expostos pelo OpenRGB;
- listar fans e canais PWM expostos pelo Linux;
- controlar manualmente canais PWM detectados;
- exibir sensores do sistema com o comando sensors;
- alternar perfis automaticamente com base em temperaturas do CPU;
- usar perfis nomeados de jogo, filme e silêncio;
- rodar em background no boot com um serviço systemd;
- oferecer uma interface gráfica simples.
- detectar todos os monitores do desktop e LCDs USB candidatos;
- capturar as telas do desktop em PNG e gerar painéis SVG personalizados.

## Recursos principais
- controle de cor estática
- modos de efeito como breathing, rainbow e wave
- leitura de sensores e temperaturas
- monitoramento automático com perfis por temperatura
- serviço de background para inicialização automática
- interface gráfica simples para alternar perfis

## Novos comandos úteis

```bash
python3 app.py scan
python3 app.py fans
python3 app.py fan-set --pwm /sys/class/hwmon/hwmon3/pwm2 --value 128
python3 app.py rgb-all --color 00AAFF --brightness 60 --mode static
python3 app.py screens
python3 app.py screen-capture
python3 app.py screen-theme --title "Meu PC" --background 10131A --accent 00AAFF
python3 gui.py
```

As capturas e painéis são salvos em `screens/`. O projeto identifica LCDs USB, mas enviar imagens diretamente ao LCD do THICC Q60 ainda requer um protocolo/API compatível do dispositivo; essa limitação não impede capturar e preparar o conteúdo personalizado.

## Testes

```bash
python3 -m unittest discover -s tests -v
python3 gui.py --self-test
```

O `--self-test` abre a interface GTK, executa as ações dos botões com um backend simulado e fecha automaticamente.

Consulte o guia completo em [GUIA.md](GUIA.md).
