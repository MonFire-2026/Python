import os
import time
import json
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import mysql.connector
import psutil
from rich import print


CODIGOS_PYTHON = ("CPU_USO", "RAM_USO", "DISCO_USO")
INTERVALO_CAPTURA = 2
JANELA_CPU_SEGUNDOS = 10
configuracoes = {}
estados_alerta = {}
PESO_NIVEL = {"Normal": 0, "Atenção": 1, "Crítico": 2}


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
        INNER JOIN nivel_alerta AS nivel_atencao
            ON nivel_atencao.estado = 'Atenção'
        INNER JOIN metrica_alerta AS atencao
            ON atencao.fk_configuracao_maquina = cm.id
            AND atencao.fk_nivel_alerta = nivel_atencao.id
        INNER JOIN nivel_alerta AS nivel_critico
            ON nivel_critico.estado = 'Crítico'
        INNER JOIN metrica_alerta AS critico
            ON critico.fk_configuracao_maquina = cm.id
            AND critico.fk_nivel_alerta = nivel_critico.id
        WHERE cm.fk_maquina = %s
            AND cm.ativa = 1
            AND comp.status_atividade = 1
            AND tc.codigo IN ('CPU_USO', 'RAM_USO', 'DISCO_USO')
        """,
        (maquina_id,),
    )

    configuracoes.clear()
    for linha in cursor.fetchall():
        configuracao_id, codigo, limite_atencao, limite_critico = linha[:4]
        nome_maquina, nome_empresa, nome_componente, unidade = linha[4:]

        configuracoes[codigo] = {
            "id": configuracao_id,
            "limite_atencao": float(limite_atencao),
            "limite_critico": float(limite_critico),
            "nome_maquina": nome_maquina,
            "nome_empresa": nome_empresa,
            "nome_componente": nome_componente,
            "unidade": unidade,
        }


def buscar_configuracao(codigo):
    return configuracoes.get(codigo)


def classificar_captura(valor, configuracao):
    if valor >= configuracao["limite_critico"]:
        return "Crítico"
    if valor >= configuracao["limite_atencao"]:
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


def CPU():
    if buscar_configuracao("CPU_USO") is None:
        return None

    porcentagem_de_uso_cpu = psutil.cpu_percent(interval=JANELA_CPU_SEGUNDOS)
    print(f"CPU: [green]{porcentagem_de_uso_cpu:.2f}%[/green]")
    return "CPU_USO", porcentagem_de_uso_cpu


def RAM():
    if buscar_configuracao("RAM_USO") is None:
        return None

    porcentagem_de_uso_ram = psutil.virtual_memory().percent
    print(f"RAM: [green]{porcentagem_de_uso_ram:.2f}%[/green]")
    return "RAM_USO", porcentagem_de_uso_ram


def Disco():
    if buscar_configuracao("DISCO_USO") is None:
        return None

    porcentagem_de_uso_disco = psutil.disk_usage(caminho_disco_monitorado()).percent
    print(f"Disco: [green]{porcentagem_de_uso_disco:.2f}%[/green]")
    return "DISCO_USO", porcentagem_de_uso_disco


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
                leituras = [leitura for leitura in (CPU(), RAM(), Disco()) if leitura]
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

            # A leitura da CPU já aguarda dez segundos antes de salvar o ciclo.
            if "CPU_USO" not in configuracoes:
                time.sleep(INTERVALO_CAPTURA)
    except KeyboardInterrupt:
        print("\n[yellow]Coletor Python encerrado.[/yellow]")
    finally:
        cursor.close()
        conexao.close()


if __name__ == "__main__":
    main()
