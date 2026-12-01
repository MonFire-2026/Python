import os
import time
import json
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import mysql.connector
import psutil
from dotenv import load_dotenv
from rich import print

load_dotenv()   


CODIGOS_PYTHON = (
    "CPU_USO", "RAM_USO", "RAM_SWAP_ENTRADA", "RAM_SWAP_SAIDA", "RAM_PSI_SOME", "RAM_PSI_FULL","DISCO_USO", "DISCO_TOTAL",
    "DISCO_DISPONIVEL", "DISCO_EM_USO", "DISCO_LEITURA",
    "DISCO_ESCRITA", "DISCO_LATENCIA",
)
INTERVALO_CAPTURA = 2
configuracoes = {}
estados_alerta = {}
PESO_NIVEL = {"Normal": 0, "Atenção": 1, "Crítico": 2}
ultima_io_disco = None
leitura_swap_anterior = {}


def inteiro_positivo_do_ambiente(nome):
    valor = os.getenv(nome, "").strip()

    try:
        numero = int(valor)
    except ValueError as erro:
        raise ValueError(f"A variável {nome} deve ser um inteiro positivo.") from erro

    if numero <= 0:
        raise ValueError(f"A variável {nome} deve ser um inteiro positivo.")

    return numero


def conectar_banco():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "3306")),
        database=os.getenv("DB_NAME", "MonFire"),
        user=os.getenv("DB_USER", "aluno"),
        password=os.getenv("DB_PASS", "sptech"),
    )


def preparar_leitura_do_host():
    proc_do_host = "/host/proc"

    if os.path.isdir(proc_do_host):
        psutil.PROCFS_PATH = proc_do_host
        print(f"[cyan]CPU e RAM serão lidas de {proc_do_host}.[/cyan]")


def carregar_configuracoes(cursor, maquina_id):
    cursor.execute(
        """
        SELECT
            cm.id,
            tc.codigo,
            atencao.limite,
            critico.limite,
            m.nome,
            e.unidade,
            tc.nome,
            mc.unidade_medida
        FROM configuracao_maquina AS cm
        INNER JOIN maquina AS m ON m.id = cm.fk_maquina
        INNER JOIN empresa AS e ON e.id = m.fk_empresa
        INNER JOIN componente AS comp ON comp.id = cm.fk_componente
        INNER JOIN tipo_componente AS tc ON tc.id = comp.fk_tipo_componente
        INNER JOIN metrica_componente AS mc ON mc.id = tc.fk_metrica_componente
        LEFT JOIN nivel_alerta AS nivel_atencao
            ON nivel_atencao.estado = 'Atenção'
        LEFT JOIN metrica_alerta AS atencao
            ON atencao.fk_configuracao_maquina = cm.id
            AND atencao.fk_nivel_alerta = nivel_atencao.id
        LEFT JOIN nivel_alerta AS nivel_critico
            ON nivel_critico.estado = 'Crítico'
        LEFT JOIN metrica_alerta AS critico
            ON critico.fk_configuracao_maquina = cm.id
            AND critico.fk_nivel_alerta = nivel_critico.id
        WHERE cm.fk_maquina = %s
            AND cm.ativa = 1
            AND comp.status_atividade = 1
            AND tc.codigo IN ('CPU_USO', 'RAM_USO', 'RAM_SWAP_ENTRADA', 'RAM_SWAP_SAIDA', 'RAM_PSI_SOME', 'RAM_PSI_FULL', 'DISCO_USO', 'DISCO_TOTAL',
                'DISCO_DISPONIVEL', 'DISCO_EM_USO', 'DISCO_LEITURA',
                'DISCO_ESCRITA', 'DISCO_LATENCIA')
        """,
        (maquina_id,),
    )

    configuracoes.clear()
    for linha in cursor.fetchall():
        configuracao_id, codigo, limite_atencao, limite_critico = linha[:4]
        nome_maquina, nome_empresa, nome_componente, unidade = linha[4:]

        configuracoes[codigo] = {
            "id": configuracao_id,
            "limite_atencao": float(limite_atencao) if limite_atencao is not None else None,
            "limite_critico": float(limite_critico) if limite_critico is not None else None,
            "nome_maquina": nome_maquina,
            "nome_empresa": nome_empresa,
            "nome_componente": nome_componente,
            "unidade": unidade,
        }


def buscar_configuracao(codigo):
    return configuracoes.get(codigo)


def classificar_captura(valor, configuracao):
    if configuracao["limite_critico"] is not None and valor >= configuracao["limite_critico"]:
        return "Crítico"
    if configuracao["limite_atencao"] is not None and valor >= configuracao["limite_atencao"]:
        return "Atenção"
    return "Normal"


def montar_mensagem_slack(codigo, valor, configuracao, nivel):
    simbolo = "🔴" if nivel == "Crítico" else "🟡"
    limite = configuracao[
        "limite_critico" if nivel == "Crítico" else "limite_atencao"
    ]

    return "\n".join([
        f"{simbolo} *Alerta {nivel} - MonFire*",
        f"*Empresa:* {configuracao['nome_empresa']}",
        f"*Máquina:* {configuracao['nome_maquina']}",
        f"*Componente:* {configuracao['nome_componente']} ({codigo})",
        f"*Valor capturado:* {valor:.2f} {configuracao['unidade']}",
        f"*Limite atingido:* {limite:.2f} {configuracao['unidade']}",
        f"*Data e hora:* {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}",
    ])


def enviar_alerta_slack(webhook_url, mensagem):
    corpo = json.dumps({"text": mensagem}).encode("utf-8")
    requisicao = Request(
        webhook_url,
        data=corpo,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urlopen(requisicao, timeout=10) as resposta:
            retorno = resposta.read().decode("utf-8")
            return resposta.status == 200 and retorno == "ok"
    except HTTPError as erro:
        detalhe = erro.read().decode("utf-8")
        print(f"[bold red]Slack recusou a mensagem: {detalhe}[/bold red]")
        return False
    except (URLError, TimeoutError) as erro:
        print(f"[bold red]Erro de conexão com o Slack: {erro}[/bold red]")
        return False


def verificar_alertas(leituras, webhook_url):
    for codigo, valor in leituras:
        configuracao = buscar_configuracao(codigo)
        if configuracao is None:
            continue

        nivel_atual = classificar_captura(valor, configuracao)
        nivel_anterior = estados_alerta.get(codigo, "Normal")
        piorou = PESO_NIVEL[nivel_atual] > PESO_NIVEL[nivel_anterior]

        if piorou and nivel_atual != "Normal":
            mensagem = montar_mensagem_slack(
                codigo, valor, configuracao, nivel_atual
            )
            if not enviar_alerta_slack(webhook_url, mensagem):
                continue

            print(f"[bold yellow]Alerta {nivel_atual} enviado ao Slack.[/bold yellow]")

        estados_alerta[codigo] = nivel_atual


def caminho_disco_monitorado():
    if os.path.isdir("/host"):
        return "/host"

    if os.name == "nt":
        return "C:\\"

    return "/"


def leituras_disco():
    """Retorna capacidade em GB, uso em %, taxas em MB/s e latência média em ms."""
    global ultima_io_disco
    resultado = []
    if any(buscar_configuracao(c) is not None for c in
           ("DISCO_USO", "DISCO_TOTAL", "DISCO_DISPONIVEL", "DISCO_EM_USO")):
        uso = psutil.disk_usage(caminho_disco_monitorado())
        gb = 1024 ** 3
        valores = {
            "DISCO_USO": uso.percent,
            "DISCO_TOTAL": uso.total / gb,
            "DISCO_DISPONIVEL": uso.free / gb,
            "DISCO_EM_USO": uso.used / gb,
        }
        resultado.extend((codigo, valores[codigo]) for codigo in valores
                         if buscar_configuracao(codigo) is not None)

    codigos_io = ("DISCO_LEITURA", "DISCO_ESCRITA", "DISCO_LATENCIA")
    if not any(buscar_configuracao(c) is not None for c in codigos_io):
        return resultado

    atual = psutil.disk_io_counters()
    if atual is None:
        return resultado
    agora = time.monotonic()
    anterior = ultima_io_disco
    ultima_io_disco = (agora, atual)
    if anterior is None:
        return resultado

    intervalo = agora - anterior[0]
    if intervalo <= 0:
        return resultado
    previo = anterior[1]
    delta_leitura = max(0, atual.read_bytes - previo.read_bytes)
    delta_escrita = max(0, atual.write_bytes - previo.write_bytes)
    valores_io = {
        "DISCO_LEITURA": delta_leitura / intervalo / (1024 ** 2),
        "DISCO_ESCRITA": delta_escrita / intervalo / (1024 ** 2),
    }
    operacoes = max(0, atual.read_count - previo.read_count) + max(0, atual.write_count - previo.write_count)
    tempo_io = max(0, atual.read_time - previo.read_time) + max(0, atual.write_time - previo.write_time)
    if operacoes:
        valores_io["DISCO_LATENCIA"] = tempo_io / operacoes
    resultado.extend((codigo, valores_io[codigo]) for codigo in valores_io
                     if buscar_configuracao(codigo) is not None)
    if "DISCO_LATENCIA" in valores_io and buscar_configuracao("DISCO_LATENCIA") is not None:
        resultado.append(("DISCO_LATENCIA", valores_io["DISCO_LATENCIA"]))
    return resultado


def CPU():
    if buscar_configuracao("CPU_USO") is None:
        return None

    porcentagem_de_uso_cpu = psutil.cpu_percent(interval=0.1)
    print(f"CPU: [green]{porcentagem_de_uso_cpu:.2f}%[/green]")
    return "CPU_USO", porcentagem_de_uso_cpu


def RAM():
    if buscar_configuracao("RAM_USO") is None:
        return None

    porcentagem_de_uso_ram = psutil.virtual_memory().percent
    print(f"RAM: [green]{porcentagem_de_uso_ram:.2f}%[/green]")
    return "RAM_USO", porcentagem_de_uso_ram

def RAM_SWAP():
    if (
        buscar_configuracao("RAM_SWAP_ENTRADA") is None
        and buscar_configuracao("RAM_SWAP_SAIDA") is None
    ):
        return []
    
    swap = psutil.swap_memory()
    agora = time.monotonic()
    anterior = leitura_swap_anterior.get("ultima")
    leitura_swap_anterior["ultima"] = (agora, swap.sin, swap.sout)

    if anterior is None or agora <= anterior[0]:
        return []

    segundos = agora - anterior[0]
    entrada_mb_s = max(0.0, (swap.sin - anterior[1]) / (1024 * 1024) / segundos)
    saida_mb_s = max(0.0, (swap.sout - anterior[2]) / (1024 * 1024) / segundos)

    resultado = []
    if buscar_configuracao("RAM_SWAP_ENTRADA") is not None:
        resultado.append(("RAM_SWAP_ENTRADA", entrada_mb_s))
    if buscar_configuracao("RAM_SWAP_SAIDA") is not None:
        resultado.append(("RAM_SWAP_SAIDA", saida_mb_s))
    return resultado

def RAM_PSI():
    if (
        buscar_configuracao("RAM_PSI_SOME") is None
        and buscar_configuracao("RAM_PSI_FULL") is None
    ):
        return []

    caminho = os.path.join(getattr(psutil, "PROCFS_PATH", "/proc"), "pressure", "memory")
    try:
        with open(caminho, "r", encoding="utf-8") as arquivo:
            linhas = arquivo.read().splitlines()
    except OSError:
        return []

    leituras = []
    for linha in linhas:
        partes = linha.split()
        if partes and partes[0] in ("some", "full"):
            codigo = f"RAM_PSI_{partes[0].upper()}"
            if buscar_configuracao(codigo) is not None:
                avg10 = next(p.split("=")[1] for p in partes if p.startswith("avg10="))
                leituras.append((codigo, float(avg10)))
    return leituras


def Disco():
    leituras = leituras_disco()
    for codigo, valor in leituras:
        print(f"{codigo}: [green]{valor:.2f}[/green]")
    return leituras


def banco(conexao, cursor, leituras):
    registros = [
        (valor, buscar_configuracao(codigo)["id"])
        for codigo, valor in leituras
        if buscar_configuracao(codigo) is not None
    ]

    if not registros:
        return 0

    cursor.executemany(
        "INSERT INTO captura (valor, fk_configuracao_maquina) VALUES (%s, %s)",
        registros,
    )
    conexao.commit()
    return len(registros)


def main():
    maquina_id = inteiro_positivo_do_ambiente("MAQUINA_ID")
    slack_webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()

    preparar_leitura_do_host()

    conexao = conectar_banco()
    cursor = conexao.cursor(buffered=True)

    try:
        carregar_configuracoes(cursor, maquina_id)
        codigos = ", ".join(configuracoes) if configuracoes else "nenhuma"
        print(f"[bold cyan]Máquina {maquina_id} | Métricas Python: {codigos}[/bold cyan]")
        if not slack_webhook_url:
            print(
                "[yellow]SLACK_WEBHOOK_URL não configurada. "
                "Alertas desativados.[/yellow]"
            )

        while True:
            try:
                leituras = [leitura for leitura in (CPU(), RAM()) if leitura]
                leituras.extend(Disco())
                leituras.extend(RAM_SWAP())
                leituras.extend(RAM_PSI())
                quantidade = banco(conexao, cursor, leituras)

                if quantidade:
                    print(f"[blue]{quantidade} captura(s) salva(s).[/blue]\n")
                    if slack_webhook_url:
                        verificar_alertas(leituras, slack_webhook_url)
                else:
                    print("[yellow]Nenhuma métrica de CPU, RAM ou Disco foi configurada.[/yellow]\n")
            except mysql.connector.Error as erro:
                conexao.rollback()
                print(f"[bold red]Erro ao salvar capturas: {erro}[/bold red]")

            time.sleep(INTERVALO_CAPTURA)
    except KeyboardInterrupt:
        print("\n[yellow]Coletor Python encerrado.[/yellow]")
    finally:
        cursor.close()
        conexao.close()


if __name__ == "__main__":
    main()
