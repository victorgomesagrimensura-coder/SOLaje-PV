import os
import json
import uuid
import math
import datetime as dt
import zipfile
import tempfile
import shutil
import re
import time
import threading
from contextlib import contextmanager
from pathlib import Path
from functools import wraps
from flask import Flask, render_template, request, jsonify, send_from_directory, session, make_response
from werkzeug.security import generate_password_hash, check_password_hash
import psycopg2
import psycopg2.extras

import geopandas as gpd
import pandas as pd
import numpy as np
import shapely
from shapely.geometry import box, Polygon
from shapely.affinity import rotate
from shapely.prepared import prep
from rasterstats import zonal_stats
import rasterio

# Configuração para o matplotlib não tentar abrir janelas no servidor
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

# Imports para PDF e Mapa Interativo
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
import folium
from branca.colormap import LinearColormap

app = Flask(__name__)

# =====================================================================
# CRONÔMETRO POR ETAPA (diagnóstico de desempenho)
# Cada fase do processamento grava quanto tempo levou, aparece no log do servidor
# e volta no JSON final em "tempos_s".
# =====================================================================
@contextmanager
def cronometrar(tempos, nome):
    ini = time.perf_counter()
    try:
        yield
    finally:
        dur = time.perf_counter() - ini
        if tempos is not None:
            tempos[nome] = round(tempos.get(nome, 0.0) + dur, 3)
        try:
            app.logger.warning('[TEMPO] %-28s %8.2f s', nome, dur)
        except Exception:
            pass

def _resumo_tempos(tempos):
    fases = {k: v for k, v in tempos.items() if not k.startswith('_')}
    total = sum(v for k, v in fases.items() if k != '0_total') or 1.0
    linhas = [f'  {k:<28} {v:>8.2f} s  {100*v/total:5.1f}%' for k, v in sorted(fases.items()) if k != '0_total']
    return '\n'.join(linhas)
app.secret_key = os.environ.get('SECRET_KEY', 'CHANGE-ME-IN-RENDER-SECRET-KEY-12345')
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=True,
    PERMANENT_SESSION_LIFETIME=dt.timedelta(days=7)
)
DATABASE_URL = os.environ.get('DATABASE_URL', '')
DB_READY = False

# =====================================================================
# BANCO NEON / CONTAS / PROJETOS / TELEMETRIA
# =====================================================================
def db_conn():
    if not DATABASE_URL:
        raise RuntimeError('DATABASE_URL não configurada. Adicione a URL do Neon no Render.')
    return psycopg2.connect(DATABASE_URL, sslmode='require', connect_timeout=8)  # sem timeout, um banco fora do ar trava a requisição por minutos

def db_init():
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS usuarios (
                id SERIAL PRIMARY KEY, nome VARCHAR(160) NOT NULL, usuario VARCHAR(80) UNIQUE NOT NULL,
                senha_hash TEXT NOT NULL, acesso VARCHAR(30) NOT NULL DEFAULT 'Usuario', ativo BOOLEAN NOT NULL DEFAULT TRUE,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW(), ultimo_acesso TIMESTAMPTZ
            )""")
            cur.execute("""CREATE TABLE IF NOT EXISTS projetos (
                id SERIAL PRIMARY KEY, usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
                nome VARCHAR(180) NOT NULL, descricao TEXT, resultado JSONB NOT NULL DEFAULT '{}'::jsonb,
                total_potencia DOUBLE PRECISION NOT NULL DEFAULT 0, criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW(), atualizado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
            cur.execute("""CREATE TABLE IF NOT EXISTS uso_eventos (
                id BIGSERIAL PRIMARY KEY, usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
                funcao VARCHAR(80) NOT NULL, rota VARCHAR(120), criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
            cur.execute('CREATE INDEX IF NOT EXISTS idx_projetos_usuario ON projetos(usuario_id)')
            cur.execute('CREATE INDEX IF NOT EXISTS idx_uso_funcao ON uso_eventos(funcao)')
            conn.commit()

def current_user():
    uid = session.get('user_id')
    if not uid: return None
    with db_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('SELECT id,nome,usuario,acesso,ativo,ultimo_acesso FROM usuarios WHERE id=%s', (uid,))
            return cur.fetchone()

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get('user_id'):
            return jsonify({'erro': 'Sessão expirada. Faça login novamente.'}), 401
        return fn(*args, **kwargs)
    return wrapper

def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        u = current_user()
        if not u or u['acesso'] != 'Administrador': return jsonify({'erro': 'Acesso administrativo não autorizado.'}), 403
        return fn(*args, **kwargs)
    return wrapper

def log_use(funcao, rota=None):
    try:
        uid = session.get('user_id')
        if uid:
            with db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute('INSERT INTO uso_eventos(usuario_id,funcao,rota) VALUES(%s,%s,%s)', (uid, funcao, rota or request.path))
                    conn.commit()
    except Exception:
        pass

@app.before_request
def ensure_database():
    global DB_READY
    if (request.path.startswith('/api/') or request.path == '/') and not DB_READY:
        try:
            db_init()
            DB_READY = True
        except Exception as e:
            app.logger.warning(f"Aviso na inicialização do Banco de Dados: {e}")

@app.route('/api/auth/register', methods=['POST'])
def api_register():
    global DB_READY
    try:
        if not DB_READY:
            db_init(); DB_READY = True
    except Exception as e:
        app.logger.exception('Falha ao inicializar banco no cadastro')
        return jsonify({'erro': 'Não foi possível conectar ao banco de dados. Verifique DATABASE_URL no Render.'}), 503
    data = request.get_json(silent=True) or {}
    nome = str(data.get('nome', '')).strip(); usuario = str(data.get('usuario', '')).strip().lower(); senha = str(data.get('senha', ''))
    if len(nome) < 2 or len(usuario) < 3 or len(senha) < 6:
        return jsonify({'erro': 'Preencha nome, usuário e uma senha com pelo menos 6 caracteres.'}), 400
    try:
        with db_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute('SELECT COUNT(*) AS n FROM usuarios'); primeiro = (cur.fetchone()['n'] == 0)
                cur.execute('INSERT INTO usuarios(nome,usuario,senha_hash,acesso) VALUES(%s,%s,%s,%s) RETURNING id,nome,usuario,acesso', 
                            (nome, usuario, generate_password_hash(senha), 'Administrador' if primeiro else 'Usuario'))
                u = cur.fetchone(); conn.commit()
        return jsonify({'sucesso': True, 'mensagem': 'Conta criada com sucesso.', 'usuario': dict(u)})
    except psycopg2.errors.UniqueViolation:
        return jsonify({'erro': 'Este usuário já existe.'}), 409
    except Exception as e: return jsonify({'erro': str(e)}), 500

@app.route('/api/auth/login', methods=['POST'])
def api_login():
    global DB_READY
    try:
        if not DB_READY:
            db_init(); DB_READY = True
    except Exception as e:
        app.logger.exception('Falha ao inicializar banco no login')
        return jsonify({'erro': 'Não foi possível conectar ao banco de dados. Verifique DATABASE_URL no Render.'}), 503
    data = request.get_json(silent=True) or {}; usuario = str(data.get('usuario', '')).strip().lower(); senha = str(data.get('senha', ''))
    try:
        with db_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute('SELECT id,nome,usuario,senha_hash,acesso,ativo FROM usuarios WHERE usuario=%s', (usuario,)); u = cur.fetchone()
                if not u or not u['ativo'] or not check_password_hash(u['senha_hash'], senha): return jsonify({'erro': 'Usuário ou senha inválidos.'}), 401
                cur.execute('UPDATE usuarios SET ultimo_acesso=NOW() WHERE id=%s', (u['id'],)); conn.commit()
        session.clear()
        session['user_id'] = int(u['id'])
        session.permanent = True
        log_use('login', '/api/auth/login')
        return jsonify({'sucesso': True, 'usuario': {'id': u['id'], 'nome': u['nome'], 'usuario': u['usuario'], 'acesso': u['acesso']}})
    except Exception as e: return jsonify({'erro': str(e)}), 500

@app.route('/api/auth/me')
def api_me():
    u = current_user()
    if not u: return jsonify({'erro': 'Não autenticado.'}), 401
    return jsonify({'usuario': dict(u)})

@app.route('/api/auth/logout', methods=['POST'])
def api_logout():
    session.clear(); return jsonify({'sucesso': True})

@app.route('/api/dashboard')
@login_required
def api_dashboard():
    u = current_user(); log_use('dashboard', '/api/dashboard')
    with db_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT id,nome,descricao,total_potencia,TO_CHAR(atualizado_em,'DD/MM/YYYY HH24:MI') AS updated_at FROM projetos WHERE usuario_id=%s ORDER BY atualizado_em DESC", (u['id'],)); projetos = cur.fetchall()
            cur.execute("SELECT COUNT(*) AS n, COALESCE(SUM(total_potencia),0) AS kwp FROM projetos WHERE usuario_id=%s", (u['id'],)); p = cur.fetchone()
            cur.execute("SELECT COUNT(*) AS n FROM uso_eventos WHERE usuario_id=%s AND funcao NOT IN ('login','dashboard')", (u['id'],)); a = cur.fetchone()['n']
    return jsonify({'stats': {'projetos': p['n'], 'potencia_kwp': float(p['kwp'] or 0), 'analises': a, 'ultimo_acesso': u['ultimo_acesso'].strftime('%d/%m/%Y %H:%M') if u['ultimo_acesso'] else 'agora'}, 'projetos': [dict(x) for x in projetos]})

@app.route('/api/projects', methods=['POST'])
@login_required
def create_project():
    d = request.get_json(silent=True) or {}; nome = str(d.get('nome', 'Projeto sem nome')).strip()[:180] or 'Projeto sem nome'; desc = str(d.get('descricao', ''))
    with db_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('INSERT INTO projetos(usuario_id,nome,descricao) VALUES(%s,%s,%s) RETURNING id,nome,descricao,total_potencia,atualizado_em', (session['user_id'], nome, desc)); p = cur.fetchone(); conn.commit()
    log_use('projeto_criado', '/api/projects'); return jsonify({'project': dict(p)})

@app.route('/api/projects/<int:pid>', methods=['GET', 'PUT', 'DELETE'])
@login_required
def project_api(pid):
    with db_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('SELECT * FROM projetos WHERE id=%s AND usuario_id=%s', (pid, session['user_id'])); p = cur.fetchone()
            if not p: return jsonify({'erro': 'Projeto não encontrado.'}), 404
            if request.method == 'GET': return jsonify({'project': dict(p)})
            if request.method == 'DELETE':
                cur.execute('DELETE FROM projetos WHERE id=%s AND usuario_id=%s', (pid, session['user_id'])); conn.commit(); log_use('projeto_excluido', '/api/projects'); return jsonify({'sucesso': True})
            d = request.get_json(silent=True) or {}; nome = str(d.get('nome', p['nome'])).strip()[:180] or p['nome']; desc = str(d.get('descricao', p['descricao'] or '')); resultado = d.get('resultado', p['resultado']) or {}; potencia = float(d.get('total_potencia', resultado.get('total_potencia', p['total_potencia'] or 0)) or 0)
            cur.execute("UPDATE projetos SET nome=%s,descricao=%s,resultado=%s,total_potencia=%s,atualizado_em=NOW() WHERE id=%s RETURNING id,nome,descricao,total_potencia,TO_CHAR(atualizado_em,'DD/MM/YYYY HH24:MI') AS updated_at", (nome, desc, psycopg2.extras.Json(resultado), potencia, pid)); p = cur.fetchone(); conn.commit()
    log_use('projeto_salvo', '/api/projects'); return jsonify({'project': dict(p)})

@app.route('/api/admin/stats')
@admin_required
def admin_stats():
    with db_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('SELECT COUNT(*) AS n FROM usuarios WHERE ativo=TRUE'); users = cur.fetchone()['n']
            cur.execute('SELECT COUNT(*) AS n FROM projetos'); projects = cur.fetchone()['n']
            cur.execute("SELECT COUNT(*) AS n FROM uso_eventos WHERE funcao NOT IN ('login','dashboard')"); analyses = cur.fetchone()['n']
            cur.execute("SELECT funcao,COUNT(*) AS n FROM uso_eventos WHERE funcao NOT IN ('login','dashboard') GROUP BY funcao ORDER BY n DESC LIMIT 1"); top = cur.fetchone()
            cur.execute("SELECT u.usuario,COUNT(DISTINCT p.id) AS projetos,COUNT(DISTINCT e.id) FILTER (WHERE e.funcao NOT IN ('login','dashboard')) AS analises,TO_CHAR(u.ultimo_acesso,'DD/MM/YYYY HH24:MI') AS ultimo_acesso FROM usuarios u LEFT JOIN projetos p ON p.usuario_id=u.id LEFT JOIN uso_eventos e ON e.usuario_id=u.id GROUP BY u.id ORDER BY u.ultimo_acesso DESC NULLS LAST"); lista = cur.fetchall()
    return jsonify({'usuarios': users, 'projetos': projects, 'analises': analyses, 'top_function': top['funcao'] if top else None, 'usuarios_lista': [dict(x) for x in lista]})


UPLOAD_FOLDER = 'uploads'
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# =====================================================================
# CONSTANTES DE CONFIGURAÇÃO
# =====================================================================
TARIFA_ENERGIA_KWH = 0.74  # R$ por kWh
CO2_EMISSION_FACTOR = 0.38  # kg CO2 por kWh
CUSTO_KWP_INSTALADO = 3500  # R$ por kWp
CUSTO_MODULO_UNITARIO = 750  # R$ por módulo
CUSTO_INVERSOR_UNITARIO = 2800  # R$ por inversor
CUSTO_ESTRUTURA_KIT_5 = 179.19 
CUSTO_CABO_KIT_5 = 290.19    
CUSTO_CONECTORES_KIT_5 = 34.91 
MODULOS_POR_INVERSOR = 7 
FATOR_ATENUACAO_SOMBREAMENTO = 0.75 
FRACAO_MENSAL_ENERGIA = {
    "Jan": 0.088, "Fev": 0.087, "Mar": 0.083, "Abr": 0.077,
    "Mai": 0.074, "Jun": 0.074, "Jul": 0.074, "Ago": 0.083,
    "Set": 0.090, "Out": 0.092, "Nov": 0.090, "Dez": 0.088
}
IRRADIANCIA_PADRAO_KWH_M2_ANO = 1800 
PR_BASE = 0.80

# =====================================================================
# FUNÇÕES DE CÁLCULO, GRÁFICOS E RELATÓRIOS
# =====================================================================

def calcular_sombreamento_compensado(median_value):
    proporcao_sombra = (255.0 - median_value) / 255.0
    perda_percentual_real = proporcao_sombra * FATOR_ATENUACAO_SOMBREAMENTO * 100
    return max(0.0, min(100.0, perda_percentual_real))

def salvar_grafico_mensal(dados_mensal: dict, pasta_saida: str, run_id: str) -> str:
    meses = list(dados_mensal.keys())
    valores = list(dados_mensal.values())
    plt.figure(figsize=(8, 4))
    plt.bar(meses, valores, color='orange')
    plt.title('Energia Mensal Estimada (kWh)')
    plt.ylabel('kWh')
    plt.grid(axis='y')
    caminho_arquivo = os.path.join(pasta_saida, f'grafico_energia_mensal_{run_id}.png')
    plt.savefig(caminho_arquivo)
    plt.close()
    return caminho_arquivo

def salvar_grafico_mensal_comparado(mensal_gerada: dict, mensal_consumo: dict, pasta_saida: str, run_id: str) -> str:
    meses = list(mensal_gerada.keys())
    gerada = list(mensal_gerada.values())
    consumo = list(mensal_consumo.values())
    plt.figure(figsize=(8, 4))
    plt.bar(meses, gerada, color='orange', label='Geração Estimada (kWh)')
    plt.plot(meses, consumo, color='blue', marker='o', label='Consumo Fixo (kWh)')
    plt.title('Geração Estimada x Consumo Fixo')
    plt.ylabel('kWh')
    plt.legend()
    plt.grid(axis='y')
    caminho_arquivo = os.path.join(pasta_saida, f'grafico_mensal_comparado_{run_id}.png')
    plt.savefig(caminho_arquivo)
    plt.close()
    return caminho_arquivo

def salvar_grafico_payback(investimento: float, receita_ano: float, anos_estimados: int, pasta_saida: str, run_id: str) -> str:
    anos = list(range(anos_estimados + 1))
    fluxo_caixa = [-investimento] + [receita_ano] * anos_estimados
    acumulado = []
    soma = 0
    for f in fluxo_caixa:
        soma += f
        acumulado.append(soma)
    plt.figure(figsize=(8, 4))
    plt.plot(anos, acumulado, marker='o')
    plt.axhline(0, color='gray', linestyle='--')
    plt.title('Fluxo de Caixa Acumulado (Payback)')
    plt.xlabel('Ano')
    plt.ylabel('Saldo acumulado (R$)')
    plt.grid(True)
    caminho_arquivo = os.path.join(pasta_saida, f'grafico_payback_{run_id}.png')
    plt.savefig(caminho_arquivo)
    plt.close()
    return caminho_arquivo

def gerar_pdf_relatorio(caminho_pdf: str, total_pot: float, energia_total: float,
                        rendimento_especifico: float, pr_value: float, total_mod: int,
                        co2_ev: float, caminho_grafico_mensal: str, sombreamento_medio_percentual: float = None,
                        caminho_grafico_payback: str = None, caminho_grafico_comparado: str = None,
                        investimento_total: float = None, receita_ano: float = None,
                        payback_anos: float = None, inversores_necessarios: int = None):
    c = canvas.Canvas(caminho_pdf, pagesize=A4)
    largura, altura = A4
    c.setFont("Helvetica-Bold", 14)
    c.drawString(2*cm, altura - 2*cm, "Relatório Técnico do Sistema Fotovoltaico - SOLaje PV")

    c.setFont("Helvetica", 12)
    text_lines = [
        f"Potência total instalada: {total_pot:.2f} kWp",
        f"Energia estimada anual: {energia_total:,.0f} kWh",
        f"Rendimento específico: {rendimento_especifico:,.2f} kWh/kWp",
        f"PR estimado: {pr_value:.2f} %",
        f"Módulos instalados: {int(total_mod)}"
    ]
    if sombreamento_medio_percentual is not None and sombreamento_medio_percentual > 0:
        text_lines.append(f"Perda média de rendimento por sombreamento: {sombreamento_medio_percentual:.2f} %")
    text_lines.append(f"CO2 evitado: {co2_ev:,.0f} kg/ano")
    
    if investimento_total is not None:
        text_lines.append(f"Investimento estimado: R$ {investimento_total:,.2f}")
    if receita_ano is not None:
        text_lines.append(f"Receita anual estimada: R$ {receita_ano:,.2f}")
    if payback_anos is not None and payback_anos != float('inf'):
        text_lines.append(f"Payback estimado: {payback_anos:.1f} anos")
    elif payback_anos == float('inf'):
        text_lines.append("Payback estimado: Não aplicável (receita anual zero)")
    if inversores_necessarios is not None:
        text_lines.append(f"Inversores necessários: {inversores_necessarios}")

    text_y = altura - 3*cm
    for linha in text_lines:
        c.drawString(2*cm, text_y, linha)
        text_y -= 0.8*cm

    if os.path.exists(caminho_grafico_mensal):
        c.drawImage(ImageReader(caminho_grafico_mensal), 2*cm, text_y - 8*cm, width=16*cm, height=8*cm)
    text_y -= 9*cm

    # CORREÇÃO DA PAGINAÇÃO DO PDF: Se o gráfico ultrapassar a margem inferior, cria nova página
    if caminho_grafico_comparado and os.path.exists(caminho_grafico_comparado):
        if (text_y - 8*cm) < 2*cm:
            c.showPage()
            c.setFont("Helvetica-Bold", 14)
            c.drawString(2*cm, altura - 2*cm, "Comparativo Mensal - Geração x Consumo")
            text_y = altura - 3*cm
        c.drawImage(ImageReader(caminho_grafico_comparado), 2*cm, text_y - 8*cm, width=16*cm, height=8*cm)
        text_y -= 9*cm

    if caminho_grafico_payback and os.path.exists(caminho_grafico_payback):
        c.showPage()
        c.setFont("Helvetica-Bold", 14)
        c.drawString(2*cm, altura - 2*cm, "Gráfico de Payback")
        c.drawImage(ImageReader(caminho_grafico_payback), 2*cm, altura - 15*cm, width=16*cm, height=8*cm)
    
    c.save()

def gerar_mapa_interativo_html(telhados: gpd.GeoDataFrame, modulos: gpd.GeoDataFrame, caminho_html: str):
    telhados_wgs84 = telhados.to_crs(epsg=4326).copy()
    modulos_wgs84 = modulos.to_crs(epsg=4326).copy()

    if telhados_wgs84.empty:
        return None
    centroide = telhados_wgs84.geometry.centroid.iloc[0]

    if "irr_kwh_m2" not in telhados_wgs84.columns:
        telhados_wgs84["irr_kwh_m2"] = IRRADIANCIA_PADRAO_KWH_M2_ANO

    if "_median" in telhados_wgs84.columns:
        telhados_wgs84["sombreamento_percent"] = telhados_wgs84["_median"].fillna(255.0).apply(calcular_sombreamento_compensado)
    else:
        telhados_wgs84["sombreamento_percent"] = 0.0

    energia_bruta_estim_kwh_com_pr_base = telhados_wgs84["pot_kWp"] * telhados_wgs84["irr_kwh_m2"] * PR_BASE
    telhados_wgs84["energia_estim_kwh"] = energia_bruta_estim_kwh_com_pr_base * (1 - telhados_wgs84["sombreamento_percent"] / 100)
    telhados_wgs84["energia_estim_kwh"] = telhados_wgs84["energia_estim_kwh"].fillna(0)

    divisor_pr = telhados_wgs84["pot_kWp"] * telhados_wgs84["irr_kwh_m2"]
    telhados_wgs84["pr_ajustado_percent"] = (telhados_wgs84["energia_estim_kwh"] / divisor_pr.replace(0, 1e-9)) * 100
    telhados_wgs84.loc[divisor_pr == 0, "pr_ajustado_percent"] = 0 

    telhados_wgs84["co2_ev_kg"] = telhados_wgs84["energia_estim_kwh"] * CO2_EMISSION_FACTOR
    
    custo_estrutura_unit = CUSTO_ESTRUTURA_KIT_5 / 5
    custo_cabo_unit = CUSTO_CABO_KIT_5 / 5
    custo_conectores_unit = CUSTO_CONECTORES_KIT_5 / 5

    telhados_wgs84["num_inversores"] = (telhados_wgs84["num_modulos"] / MODULOS_POR_INVERSOR).apply(math.ceil)
    telhados_wgs84["custo_modulos"] = telhados_wgs84["num_modulos"] * CUSTO_MODULO_UNITARIO
    telhados_wgs84["custo_inversores"] = telhados_wgs84["num_inversores"] * CUSTO_INVERSOR_UNITARIO
    telhados_wgs84["custo_estrutura"] = telhados_wgs84["num_modulos"] * custo_estrutura_unit
    telhados_wgs84["custo_cabo"] = telhados_wgs84["num_modulos"] * custo_cabo_unit
    telhados_wgs84["custo_conectores"] = telhados_wgs84["num_modulos"] * custo_conectores_unit
    telhados_wgs84["custo_total"] = (
        telhados_wgs84["custo_modulos"] + telhados_wgs84["custo_inversores"] +
        telhados_wgs84["custo_estrutura"] + telhados_wgs84["custo_cabo"] + telhados_wgs84["custo_conectores"]
    )

    if "altura" not in telhados_wgs84.columns:
        telhados_wgs84["altura"] = 3.0
    telhados_wgs84["altura"] = telhados_wgs84["altura"].fillna(3.0)

    cores = ["#000004", "#2c115f", "#721f81", "#b63679", "#f1605d", "#feb078", "#fcfdbf"]
    valores_colormap = telhados_wgs84["irr_kwh_m2"]
    
    if valores_colormap.min() == valores_colormap.max():
        vmin_cmap = valores_colormap.min() * 0.9 if valores_colormap.min() > 0 else 0
        vmax_cmap = valores_colormap.max() * 1.1 if valores_colormap.max() > 0 else 1
        if vmin_cmap == vmax_cmap:
             vmin_cmap = 0
             vmax_cmap = 1 if valores_colormap.max() == 0 else valores_colormap.max() * 1.1
    else:
        vmin_cmap = valores_colormap.min()
        vmax_cmap = valores_colormap.max()

    colormap = LinearColormap(colors=cores, vmin=vmin_cmap, vmax=vmax_cmap)
    telhados_wgs84["cor_preenchimento"] = telhados_wgs84["irr_kwh_m2"].apply(colormap)

    if not modulos_wgs84.empty:
        alturas_dict = telhados_wgs84['altura'].to_dict()
        if "id_telhado" in modulos_wgs84.columns:
            modulos_wgs84['base_height'] = modulos_wgs84['id_telhado'].map(alturas_dict).fillna(3.0) + 0.2
        else:
            modulos_wgs84['base_height'] = 3.2
        modulos_wgs84['extrude_height'] = modulos_wgs84['base_height'] + 0.1

    telhados_json = telhados_wgs84.to_json()
    modulos_json = modulos_wgs84.to_json() if not modulos_wgs84.empty else '{"type": "FeatureCollection", "features": []}'

    html_template = f"""<!DOCTYPE html>
    <html lang="pt-BR">
    <head>
        <meta charset="utf-8">
        <title>Dashboard Geoespacial 3D - Solares</title>
        <meta name="viewport" content="initial-scale=1,maximum-scale=1,user-scalable=no">
        <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&display=swap" rel="stylesheet">
        <link href="https://unpkg.com/maplibre-gl@3.6.2/dist/maplibre-gl.css" rel="stylesheet">
        <script src="https://unpkg.com/maplibre-gl@3.6.2/dist/maplibre-gl.js"></script>
        <style>
            body {{ margin: 0; padding: 0; font-family: 'Inter', sans-serif; background-color: #111827; }}
            #map {{ position: absolute; top: 0; bottom: 0; width: 100%; }}
            .map-overlay {{
                position: absolute;
                bottom: 30px;
                right: 30px;
                background: rgba(255, 255, 255, 0.95);
                padding: 20px;
                border-radius: 12px;
                box-shadow: 0 10px 15px -3px rgba(0,0,0,0.1);
                z-index: 1;
                width: 280px;
                border: 1px solid rgba(255,255,255,0.2);
                backdrop-filter: blur(10px);
            }}
            .legend-title {{ font-weight: 700; margin-bottom: 12px; font-size: 15px; color: #111827; }}
            .legend-scale {{ display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; }}
            .legend-bar {{ height: 12px; width: 100%; background: linear-gradient(to right, #000004, #2c115f, #721f81, #b63679, #f1605d, #feb078, #fcfdbf); border-radius: 6px; }}
            .legend-labels {{ display: flex; justify-content: space-between; font-size: 13px; color: #4B5563; font-weight: 600; }}
            .map-controls-custom {{
                position: absolute;
                top: 20px;
                left: 20px;
                z-index: 2;
                background: white;
                border-radius: 8px;
                box-shadow: 0 4px 6px rgba(0,0,0,0.1);
                overflow: hidden;
            }}
            .map-controls-custom button {{
                display: block;
                width: 100%;
                padding: 10px 15px;
                border: none;
                background: white;
                border-bottom: 1px solid #eee;
                cursor: pointer;
                font-family: 'Inter', sans-serif;
                font-weight: 600;
                color: #374151;
                transition: background 0.2s;
            }}
            .map-controls-custom button:hover {{ background: #f3f4f6; }}
            .map-controls-custom button.active {{ background: #F59E0B; color: white; }}
            .map-controls-custom button:last-child {{ border-bottom: none; }}
            
            .maplibregl-popup-content {{ border-radius: 12px; padding: 15px; box-shadow: 0 10px 15px -3px rgba(0,0,0,0.1); }}
            .popup-custom {{ font-family: 'Inter', sans-serif; color: #1f2937; padding: 2px; }}
            .popup-custom h4 {{ margin: 0 0 12px 0; padding-bottom: 8px; border-bottom: 2px solid #F59E0B; color: #b45309; font-size: 16px; font-weight: 700; }}
            .popup-custom p {{ margin: 6px 0; font-size: 13px; line-height: 1.5; }}
            .popup-custom strong {{ color: #111827; }}
        </style>
    </head>
    <body>
    <div id="map"></div>
    
    <div class="map-controls-custom">
        <button id="btn-carto" class="active" onclick="switchBaseMap('carto')">Mapa Cartográfico</button>
        <button id="btn-sat" onclick="switchBaseMap('sat')">Imagem de Satélite</button>
    </div>

    <div class="map-overlay">
        <div class="legend-title">Irradiância (kWh/m²/ano)</div>
        <div class="legend-scale"><div class="legend-bar"></div></div>
        <div class="legend-labels">
            <span>{vmin_cmap:.0f}</span>
            <span>{vmax_cmap:.0f}</span>
        </div>
        <div style="margin-top: 15px; font-size: 12px; color: #6b7280; border-top: 1px solid #e5e7eb; padding-top: 10px;">
            <strong style="color: #4b5563;">Navegação 3D:</strong><br>
            Segure <b>CTRL + Arrastar</b> o mouse (ou Botão Direito) para rotacionar e explorar o modelo urbano.
        </div>
    </div>

    <script>
        const telhadosData = {telhados_json};
        const modulosData = {modulos_json};

        const styleCarto = 'https://basemaps.cartocdn.com/gl/positron-gl-style/style.json';
        const styleSat = {{
            "version": 8,
            "sources": {{
                "esri-sat": {{
                    "type": "raster",
                    "tiles": ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}"],
                    "tileSize": 256,
                    "attribution": "© Esri — Source: Esri..."
                }}
            }},
            "layers": [{{
                "id": "esri-sat-layer",
                "type": "raster",
                "source": "esri-sat",
                "minzoom": 0,
                "maxzoom": 22
            }}]
        }};

        const map = new maplibregl.Map({{
            container: 'map',
            style: styleCarto,
            center: [{centroide.x}, {centroide.y}],
            zoom: 18,
            pitch: 60,
            bearing: -20,
            antialias: true
        }});

        map.addControl(new maplibregl.NavigationControl(), 'top-right');
        map.addControl(new maplibregl.FullscreenControl(), 'top-right');

        function add3DLayers() {{
            if(!map.getSource('telhados')) {{
                map.addSource('telhados', {{ 'type': 'geojson', 'data': telhadosData }});
            }}
            if(!map.getSource('modulos')) {{
                map.addSource('modulos', {{ 'type': 'geojson', 'data': modulosData }});
            }}

            if(!map.getLayer('telhados-3d')) {{
                map.addLayer({{
                    'id': 'telhados-3d',
                    'type': 'fill-extrusion',
                    'source': 'telhados',
                    'paint': {{
                        'fill-extrusion-color': ['get', 'cor_preenchimento'],
                        'fill-extrusion-height': ['get', 'altura'],
                        'fill-extrusion-base': 0,
                        'fill-extrusion-opacity': 0.85
                    }}
                }});
            }}

            if(!map.getLayer('telhados-bordas')) {{
                map.addLayer({{
                    'id': 'telhados-bordas',
                    'type': 'line',
                    'source': 'telhados',
                    'paint': {{
                        'line-color': '#111827',
                        'line-width': 1,
                        'line-opacity': 0.6
                    }},
                    'filter': ['==', '$type', 'Polygon']
                }});
            }}

            if(!map.getLayer('modulos-3d')) {{
                map.addLayer({{
                    'id': 'modulos-3d',
                    'type': 'fill-extrusion',
                    'source': 'modulos',
                    'paint': {{
                        'fill-extrusion-color': '#f59e0b',
                        'fill-extrusion-height': ['get', 'extrude_height'],
                        'fill-extrusion-base': ['get', 'base_height'],
                        'fill-extrusion-opacity': 0.98
                    }}
                }});
            }}
        }}

        map.on('load', () => {{ add3DLayers(); }});
        
        map.on('styledata', () => {{ 
            if (map.isStyleLoaded()) {{ add3DLayers(); }}
        }});

        const popup = new maplibregl.Popup({{ closeButton: true, closeOnClick: true, maxWidth: '320px' }});

        map.on('click', 'telhados-3d', (e) => {{
            const p = e.features[0].properties;
            const propHtml = `
                <div class="popup-custom">
                    <h4>Análise do Telhado</h4>
                    <p><strong>Potência Instalada:</strong> ${{ (p.pot_kWp || 0).toFixed(2) }} kWp</p>
                    <p><strong>Irradiância:</strong> ${{ (p.irr_kwh_m2 || 0).toFixed(0) }} kWh/m²/ano</p>
                    <p><strong>Energia Estimada:</strong> ${{ (p.energia_estim_kwh || 0).toLocaleString('pt-BR', {{maximumFractionDigits:0}}) }} kWh</p>
                    <p><strong>PR Ajustado:</strong> ${{ (p.pr_ajustado_percent || 0).toFixed(1) }} %</p>
                    <p><strong>CO₂ Evitado:</strong> ${{ (p.co2_ev_kg || 0).toLocaleString('pt-BR', {{maximumFractionDigits:0}}) }} kg/ano</p>
                    <p><strong>Perda Sombream.:</strong> ${{ (p.sombreamento_percent || 0).toFixed(1) }} %</p>
                    <p><strong>Módulos Encaixados:</strong> ${{ p.num_modulos || 0 }} un</p>
                    <p><strong>Custo de Implantação:</strong> R$ ${{ (p.custo_total || 0).toLocaleString('pt-BR', {{minimumFractionDigits:2, maximumFractionDigits:2}}) }}</p>
                </div>
            `;
            popup.setLngLat(e.lngLat).setHTML(propHtml).addTo(map);
        }});

        map.on('mouseenter', 'telhados-3d', () => {{ map.getCanvas().style.cursor = 'pointer'; }});
        map.on('mouseleave', 'telhados-3d', () => {{ map.getCanvas().style.cursor = ''; }});

        function switchBaseMap(type) {{
            document.getElementById('btn-carto').classList.remove('active');
            document.getElementById('btn-sat').classList.remove('active');
            if(type === 'carto') {{
                document.getElementById('btn-carto').classList.add('active');
                map.setStyle(styleCarto);
            }} else {{
                document.getElementById('btn-sat').classList.add('active');
                map.setStyle(styleSat);
            }}
            setTimeout(() => {{ if (map.isStyleLoaded()) {{ add3DLayers(); }} }}, 150);
        }}
    </script>
    </body>
    </html>
    """
    
    with open(caminho_html, 'w', encoding='utf-8') as f:
        f.write(html_template)
    return caminho_html

# =====================================================================
# FUNÇÕES DO OTIMIZADOR ESPACIAL 2D
# =====================================================================

def angle_from_longest_edge(polygon):
    coords = list(polygon.exterior.coords)
    max_len = 0
    best_angle = 0
    for i in range(len(coords) - 1):
        dx = coords[i + 1][0] - coords[i][0]
        dy = coords[i + 1][1] - coords[i][1]
        length = np.hypot(dx, dy)
        if length > max_len:
            max_len = length
            best_angle = np.degrees(np.arctan2(dy, dx))
    return best_angle

# Limites de desempenho (podem ser ajustados por variável de ambiente no Render)
MAX_CAIXAS_POR_COMBINACAO = int(os.environ.get('SOLAJE_MAX_CAIXAS', '80000'))   # retângulos testados por orientação
PRAZO_OTIMIZACAO_S = float(os.environ.get('SOLAJE_PRAZO_OTIMIZACAO_S', '180'))  # após 60% disso, entra em modo rápido

def _melhor_grade(contem, bounds, mod_l, mod_w, espacamento, offset_steps, max_caixas):
    """Testa TODAS as posições da grade (e todos os deslocamentos) de uma só vez, em arrays numpy,
    e devolve (qtd, xs, ys) do melhor deslocamento. Equivale ao laço while antigo, sem o custo de
    criar/testar um retângulo por vez em Python."""
    xmin, ymin, xmax, ymax = bounds
    px = mod_l + espacamento
    py = mod_w + espacamento
    vazio = np.empty(0)
    nx = int(np.floor((xmax + 1e-6 - mod_l - xmin) / px)) + 1
    ny = int(np.floor((ymax + 1e-6 - mod_w - ymin) / py)) + 1
    if nx <= 0 or ny <= 0:
        return 0, vazio, vazio

    # Orçamento: telhados gigantes reduzem automaticamente a quantidade de deslocamentos testados.
    passos = max(1, int(offset_steps))
    while passos > 1 and passos * passos * nx * ny > max_caixas:
        passos -= 1
    # endpoint=False: o deslocamento de 1 célula inteira é a mesma grade do deslocamento 0 (sem a 1ª coluna),
    # então nunca produz mais módulos. Descartá-lo corta ~36% do trabalho sem perder resultado.
    ox = np.linspace(0.0, px, passos, endpoint=False)
    oy = np.linspace(0.0, py, passos, endpoint=False)

    X = xmin + ox[:, None, None, None] + np.arange(nx)[None, None, :, None] * px
    Y = ymin + oy[None, :, None, None] + np.arange(ny)[None, None, None, :] * py
    X, Y = np.broadcast_arrays(X, Y)
    valido = (X + mod_l <= xmax + 1e-6) & (Y + mod_w <= ymax + 1e-6)

    dentro = contem(X[valido], Y[valido], mod_l, mod_w)
    cheio = np.zeros(valido.shape, dtype=bool)
    cheio[valido] = dentro
    contagens = cheio.sum(axis=(2, 3))
    a, b = divmod(int(np.argmax(contagens)), passos)
    sel = cheio[a, b]
    return int(contagens[a, b]), X[a, b][sel], Y[a, b][sel]

def _caixas_para_poligonos(xs, ys, mod_l, mod_w, angulo, cx, cy):
    """Cria todos os módulos de uma vez e gira de volta para a orientação real do telhado."""
    if len(xs) == 0:
        return []
    x0, x1 = xs, xs + mod_l
    y0, y1 = ys, ys + mod_w
    px = np.stack([x0, x1, x1, x0, x0], axis=1) - cx
    py = np.stack([y0, y0, y1, y1, y0], axis=1) - cy
    th = np.radians(angulo)
    c, s = np.cos(th), np.sin(th)
    coords = np.stack([cx + px * c - py * s, cy + px * s + py * c], axis=2)
    return list(shapely.polygons(coords))

def _partes_poligonais(geom):
    """Devolve só os polígonos de uma geometria (trata MultiPolygon e GeometryCollection)."""
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == 'Polygon':
        return [geom]
    if hasattr(geom, 'geoms'):
        partes = []
        for g in geom.geoms:
            partes.extend(_partes_poligonais(g))
        return partes
    return []

def _normalizar_orientacao(valor):
    v = str(valor or 'auto').strip().lower()
    return v if v in ('auto', 'vertical', 'horizontal') else 'auto'

def _combinacoes_orientacao(ang_base, mod_l, mod_w, orientacao):
    """Orientação em relação à maior aresta do telhado: 'horizontal' = lado maior do módulo paralelo a ela;
    'vertical' = lado maior perpendicular; 'auto' testa tudo e fica com o melhor encaixe."""
    maior, menor = max(mod_l, mod_w), min(mod_l, mod_w)
    if orientacao == 'horizontal':
        return [(ang_base, maior, menor), (ang_base + 90, menor, maior)]
    if orientacao == 'vertical':
        return [(ang_base, menor, maior), (ang_base + 90, maior, menor)]
    return [
        (ang_base, mod_l, mod_w), (ang_base + 90, mod_l, mod_w),
        (ang_base, mod_w, mod_l), (ang_base + 90, mod_w, mod_l),
    ]

def _otimizar_poligono(pol, mod_l, mod_w, espacamento, offset_steps, max_caixas, orientacao='auto'):
    if pol.area < mod_l * mod_w:
        return []
    centro = pol.centroid
    cx, cy = centro.x, centro.y
    ang_base = angle_from_longest_edge(pol)
    cache = {}   # cada ângulo gira e "prepara" o polígono uma única vez (antes eram 4 vezes)

    melhor_n, melhor = 0, None
    combinacoes = _combinacoes_orientacao(ang_base, mod_l, mod_w, orientacao)
    for ang, l, w in combinacoes:
        if ang not in cache:
            rot = rotate(pol, -ang, origin=(cx, cy), use_radians=False)
            shapely.prepare(rot)
            cache[ang] = rot
        rot = cache[ang]

        def contem(xs, ys, l_, w_, _rot=rot):
            return shapely.contains(_rot, shapely.box(xs, ys, xs + l_, ys + w_))

        n, xs, ys = _melhor_grade(contem, rot.bounds, l, w, espacamento, offset_steps, max_caixas)
        if n > melhor_n:
            melhor_n, melhor = n, (xs, ys, l, w, ang)

    if not melhor_n:
        return []
    xs, ys, l, w, ang = melhor
    return _caixas_para_poligonos(xs, ys, l, w, ang, cx, cy)

def otimizar_telhado(geometria, mod_l, mod_w, espacamento, recuo=0.0, offset_steps=5,
                     max_caixas=MAX_CAIXAS_POR_COMBINACAO, orientacao='auto'):
    """Encaixa módulos em um telhado (Polygon ou MultiPolygon). Retorna lista de polígonos."""
    if geometria is None or geometria.is_empty:
        return []
    base = geometria if geometria.is_valid else shapely.make_valid(geometria)
    pol = base.buffer(-recuo) if recuo else base
    modulos = []
    for parte in _partes_poligonais(pol):
        modulos.extend(_otimizar_poligono(parte, mod_l, mod_w, espacamento, offset_steps, max_caixas, orientacao))
    return modulos

def gerar_modulos_offset(polygon, angle, mod_l, mod_w, espacamento, offset_steps=5):
    """Mantida por compatibilidade: encaixa módulos em UMA orientação."""
    cx, cy = polygon.centroid.x, polygon.centroid.y
    rot = rotate(polygon, -angle, origin=(cx, cy), use_radians=False)
    shapely.prepare(rot)
    def contem(xs, ys, l_, w_):
        return shapely.contains(rot, shapely.box(xs, ys, xs + l_, ys + w_))
    n, xs, ys = _melhor_grade(contem, rot.bounds, mod_l, mod_w, espacamento, offset_steps, MAX_CAIXAS_POR_COMBINACAO)
    return _caixas_para_poligonos(xs, ys, mod_l, mod_w, angle, cx, cy)

def _abrir_vetor_upload(caminho):
    ext = Path(caminho).suffix.lower()
    if ext == '.zip':
        tmpdir = tempfile.mkdtemp(prefix='solaje_vec_')
        try:
            with zipfile.ZipFile(caminho, 'r') as z:
                z.extractall(tmpdir)
            shp_files = list(Path(tmpdir).rglob('*.shp'))
            if not shp_files:
                raise ValueError('O arquivo ZIP não contém um Shapefile (.shp) válido.')
            for shp in shp_files:
                try:
                    candidate = gpd.read_file(str(shp))
                    if not candidate.empty and candidate.geometry.geom_type.isin(['Polygon','MultiPolygon']).any():
                        return candidate, tmpdir
                except Exception:
                    continue
            return gpd.read_file(str(shp_files[0])), tmpdir
        except Exception:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise

    if ext in ('.gpkg', '.geopackage'):
        try:
            layers = gpd.list_layers(caminho)
        except Exception as e:
            raise ValueError(f'Não foi possível listar as camadas do GeoPackage: {e}')

        for _, row in layers.iterrows():
            geom_type = str(row.get('geometry_type', '') or '').lower()
            if 'polygon' in geom_type:
                candidate = gpd.read_file(caminho, layer=row['name'])
                if not candidate.empty:
                    return candidate, None

        for _, row in layers.iterrows():
            try:
                candidate = gpd.read_file(caminho, layer=row['name'])
                if not candidate.empty and candidate.geometry.geom_type.isin(['Polygon','MultiPolygon']).any():
                    return candidate, None
            except Exception:
                continue

        if len(layers) > 0:
            return gpd.read_file(caminho, layer=layers.iloc[0]['name']), None
        raise ValueError('O GeoPackage não possui camadas vetoriais.')

    gdf = gpd.read_file(caminho)
    # GeoJSON (RFC 7946) sem CRS declarado é sempre WGS84
    if ext in ('.geojson', '.json') and gdf.crs is None:
        gdf = gdf.set_crs(epsg=4326)
    return gdf, None

def _validar_vetor(gdf):
    if gdf.empty:
        raise ValueError('O arquivo vetorial não possui feições.')
    if gdf.crs is None:
        raise ValueError('O arquivo vetorial não possui sistema de referência (CRS). Defina o CRS no QGIS antes de exportar.')
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].copy()
    if gdf.empty:
        raise ValueError('O arquivo vetorial não possui geometrias válidas.')
    if not gdf.crs.is_projected:
        # GeoJSON costuma vir em graus (WGS84): reprojeta sozinho para a zona UTM correta (métrica)
        try:
            gdf = gdf.to_crs(gdf.estimate_utm_crs())
        except Exception:
            raise ValueError(f'O arquivo vetorial está em {gdf.crs}. Para o cálculo de áreas e módulos, exporte em um CRS projetado métrico, como SIRGAS 2000 / UTM.')
    tipos = set(gdf.geometry.geom_type.dropna().tolist())
    if not tipos.intersection({'Polygon', 'MultiPolygon'}):
        raise ValueError('A camada selecionada não contém polígonos de telhado. No GeoPackage, selecione/exporte a camada de telhados em Polygon/MultiPolygon.')
    gdf = gdf[gdf.geometry.geom_type.isin(['Polygon','MultiPolygon'])].copy()
    return gdf

def executar_otimizacao(geopackage_path, mod_l, mod_w, espacamento, recuo, potencia,
                        raster_irradiancia_path=None, progresso=None, prazo_s=PRAZO_OTIMIZACAO_S, info=None, tempos=None,
                        orientacao='auto'):
    if tempos is None:
        tempos = {}
    with cronometrar(tempos, '1_leitura_vetor'):
        telhados, _tmpdir = _abrir_vetor_upload(geopackage_path)
    try:
        # CORREÇÃO: Reset de índice para evitar dessincronia nos arrays
        with cronometrar(tempos, '2_validacao_vetor'):
            telhados = _validar_vetor(telhados).reset_index(drop=True)
    finally:
        # o GeoDataFrame já está em memória; a pasta temporária do ZIP não é mais necessária
        if _tmpdir:
            shutil.rmtree(_tmpdir, ignore_errors=True)

    todos_modulos = []
    resultados = []
    total = len(telhados)
    inicio = time.monotonic()
    ultimo_aviso = 0.0
    modo_rapido_n = 0
    lentos = []   # (segundos, idx, área m², nº de vértices, módulos)

    for idx, geometria in enumerate(telhados.geometry):
        # Rede de segurança em dois níveis, se a análise estiver demorando demais. Medido em simulação
        # com 391 lotes reais de Salvador: 2 deslocamentos por eixo => ~1,6% menos módulos (4x mais rápido);
        # 1 deslocamento => ~4,9% menos (16x mais rápido). Com 5 (padrão) a qualidade é a do código original.
        decorrido = time.monotonic() - inicio
        passos = 5
        if prazo_s and decorrido > prazo_s * 0.9:
            passos = 1
        elif prazo_s and decorrido > prazo_s * 0.6:
            passos = 2
        if passos < 5:
            modo_rapido_n += 1
        _t0 = time.perf_counter()
        melhor_modulos = otimizar_telhado(geometria, mod_l, mod_w, espacamento, recuo,
                                          offset_steps=passos, orientacao=orientacao)
        _dt = time.perf_counter() - _t0
        if _dt > 0.05:
            try:
                lentos.append((round(_dt, 3), idx, round(float(geometria.area), 1),
                               int(shapely.get_num_coordinates(geometria)), len(melhor_modulos)))
                lentos = sorted(lentos, reverse=True)[:8]
            except Exception:
                pass
        todos_modulos.extend(melhor_modulos)
        resultados.append({
            "idx": idx,
            "num_modulos": len(melhor_modulos),
            "pot_kWp": round(len(melhor_modulos) * potencia, 2)
        })
        if progresso:
            agora = time.monotonic()
            if agora - ultimo_aviso >= 0.7 or idx + 1 == total:
                ultimo_aviso = agora
                progresso(idx + 1, total)

    tempos['3_otimizacao_telhados'] = round(time.monotonic() - inicio, 3)
    tempos['_telhados_mais_lentos'] = [
        {'segundos': a, 'idx': b, 'area_m2': c, 'vertices': d, 'modulos': e} for a, b, c, d, e in lentos]
    app.logger.warning('[TEMPO] %-28s %8.2f s  (%d telhados, modo rápido em %d)',
                       '3_otimizacao_telhados', tempos['3_otimizacao_telhados'], total, modo_rapido_n)
    for l in tempos['_telhados_mais_lentos'][:5]:
        app.logger.warning('[TEMPO]   telhado lento: %s', l)

    if info is not None:
        info['telhados_modo_rapido'] = modo_rapido_n
        info['total_telhados'] = total

    telhados['num_modulos'] = [r["num_modulos"] for r in resultados]
    telhados['pot_kWp'] = [r["pot_kWp"] for r in resultados]

    if raster_irradiancia_path:
      with cronometrar(tempos, '4_raster_zonal_stats'):
        with rasterio.open(raster_irradiancia_path) as src:
            if src.crs is None:
                raise ValueError('O raster TIF não possui CRS georreferenciado.')
            telhados_raster = telhados.to_crs(src.crs)
            stats = zonal_stats(telhados_raster.geometry, raster_irradiancia_path, stats="median", nodata=src.nodata)
        telhados["irr_kwh_m2"] = [float(s["median"]) if s["median"] is not None else 0.0 for s in stats]
        telhados["_median"] = telhados["irr_kwh_m2"]

    with cronometrar(tempos, '5a_montar_gdf_modulos'):
        modulos_gdf = gpd.GeoDataFrame(geometry=todos_modulos, crs=telhados.crs)
    telhados['num_modulos'] = telhados['num_modulos'].fillna(0).astype(int)
    
    if len(modulos_gdf) > 0:
        modulos_gdf['id_telhado'] = np.repeat(telhados.index.values, telhados['num_modulos'])

    run_id = str(uuid.uuid4())[:8]
    saida_path = os.path.join(UPLOAD_FOLDER, f"resultado_{run_id}.gpkg")
    
    with cronometrar(tempos, '5b_gravar_gpkg_telhados'):
        telhados.to_file(saida_path, layer="telhados_com_potencial", driver="GPKG")
    if len(modulos_gdf) > 0:
        with cronometrar(tempos, '5c_gravar_gpkg_modulos'):
            modulos_gdf.to_file(saida_path, layer="modulos_encaixados", driver="GPKG")
    
    total_modulos = int(telhados['num_modulos'].sum())
    total_potencia = float(telhados['pot_kWp'].sum())

    return saida_path, telhados, modulos_gdf, total_modulos, total_potencia

# =====================================================================
# MOTOR DE OTIMIZAÇÃO MESH 3D
# =====================================================================

def calcular_paineis_no_mesh_3d(area_m2, inclina_graus, mod_l, mod_w, espacamento):
    if area_m2 <= 0:
        return 0
    area_real_inclinada = area_m2 / math.cos(math.radians(inclina_graus)) if inclina_graus < 90 else area_m2
    area_modulo_com_espaco = (mod_l + espacamento) * (mod_w + espacamento)
    fator_forma_borda = 0.82
    quantidade = (area_real_inclinada / area_modulo_com_espaco) * fator_forma_borda
    return max(0, int(quantidade))

# =====================================================================
# ROTAS DA APLICAÇÃO WEB
# =====================================================================

@app.route('/uploads/<path:filename>')
def serve_upload(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)

@app.route('/healthz')
def healthz():
    try:
        with db_conn() as conn:
            with conn.cursor() as cur: cur.execute('SELECT 1'); cur.fetchone()
        return jsonify({'status':'ok','database':'neon'})
    except Exception as e:
        return jsonify({'status':'degraded','database':'error','erro':str(e)}),503

_UA_MOBILE = re.compile(r'Android.*Mobile|iPhone|iPod|Windows Phone|Opera Mini|IEMobile|Mobile Safari', re.I)

@app.route('/')
def index():
    # Celular -> templates/mobile.html (visual de app Android). Computador/tablet -> index.html.
    # ?versao=mobile | ?versao=completa força a escolha e fica salva em cookie (link "Versão completa").
    pedido = request.args.get('versao')
    pref = pedido if pedido in ('mobile', 'completa') else request.cookies.get('versao')
    if pref not in ('mobile', 'completa'):
        pref = 'mobile' if _UA_MOBILE.search(request.headers.get('User-Agent', '')) else 'completa'
    resp = make_response(render_template('mobile.html' if pref == 'mobile' else 'index.html'))
    if pedido in ('mobile', 'completa'):
        resp.set_cookie('versao', pedido, max_age=60 * 60 * 24 * 365, samesite='Lax')
    resp.headers['Vary'] = 'User-Agent, Cookie'
    return resp

@app.route('/upload_mesh_3d', methods=['POST'])
@login_required
def upload_mesh_3d():
    log_use('upload_mesh_3d','/upload_mesh_3d')
    if 'mesh_file' not in request.files:
        return jsonify({"erro": "Nenhum arquivo de malha enviado"}), 400
    
    file = request.files['mesh_file']
    if file.filename == '':
        return jsonify({"erro": "Nenhum arquivo selecionado"}), 400
        
    run_id = str(uuid.uuid4())[:8]
    ext = os.path.splitext(file.filename)[1].lower()
    nome_salvo = f"mesh_{run_id}{ext}"
    filepath = os.path.join(UPLOAD_FOLDER, nome_salvo)
    file.save(filepath)
    
    return jsonify({
        "sucesso": True,
        "run_id": run_id,
        "filename": nome_salvo,
        "url": f"/uploads/{nome_salvo}"
    })

@app.route('/processar_mesh_3d', methods=['POST'])
@login_required
def processar_mesh_3d():
    log_use('analise_3d','/processar_mesh_3d')
    try:
        dados = request.form.to_dict() if request.form else (request.get_json(silent=True) or {})
        if not dados:
            return jsonify({"erro": "Dados inválidos ou formulário vazio."}), 400

        area_desenhada = float(dados.get('area', 0))
        inclinação = float(dados.get('inclination', 0))
        azimute = float(dados.get('azimuth', 0))
        mod_l = float(dados.get('mod_l', 1.7))
        mod_w = float(dados.get('mod_w', 1.0))
        espacamento = float(dados.get('espacamento', 0.02))
        potencia = float(dados.get('potencia', 0.55))
        preco_kit_base = float(dados.get('preco_kit', 0))
        kwp_kit_base = float(dados.get('kwp_kit', 1))

        total_modulos_calculado = calcular_paineis_no_mesh_3d(area_desenhada, inclinação, mod_l, mod_w, espacamento)
        # Se o navegador enviou a quantidade escolhida no slider, respeita inclusive zero.
        # Só usa a estimativa por área quando o campo não foi enviado por versões antigas do cliente.
        if 'paineis_renderizados' in dados:
            paineis_renderizados = max(0, int(float(dados.get('paineis_renderizados', 0) or 0)))
            total_modulos = paineis_renderizados
        else:
            total_modulos = total_modulos_calculado
        total_potencia = round(total_modulos * potencia, 2)

        fator_orientacao = math.cos(math.radians(max(0, azimute - 180))) if azimute > 0 else 1.0
        pr_ajustado = PR_BASE * (0.95 + (0.05 * fator_orientacao))
        
        energia_total_gerada = total_potencia * IRRADIANCIA_PADRAO_KWH_M2_ANO * pr_ajustado
        rendimento_especifico = energia_total_gerada / total_potencia if total_potencia > 0 else 0
        co2_ev = energia_total_gerada * CO2_EMISSION_FACTOR
        receita_ano = energia_total_gerada * TARIFA_ENERGIA_KWH

        if preco_kit_base > 0 and kwp_kit_base > 0:
            investimento_estimado = (total_potencia / kwp_kit_base) * preco_kit_base
        else:
            investimento_estimado = total_potencia * CUSTO_KWP_INSTALADO

        payback = investimento_estimado / receita_ano if receita_ano > 0 else float('inf')
        anos_estimados_payback = max(int(payback) + 5, 10) if payback != float('inf') else 10
        qtd_inv = math.ceil(total_modulos / MODULOS_POR_INVERSOR) if total_modulos > 0 else 0

        run_id = str(uuid.uuid4())[:8]
        mensal_gerada = {mes: energia_total_gerada * FRACAO_MENSAL_ENERGIA[mes] for mes in FRACAO_MENSAL_ENERGIA}
        consumo_fixo_mensal_exemplo = {mes: 300 for mes in FRACAO_MENSAL_ENERGIA}
        
        caminho_grafico_mensal = salvar_grafico_mensal(mensal_gerada, UPLOAD_FOLDER, run_id)
        caminho_grafico_payback = salvar_grafico_payback(investimento_estimado, receita_ano, anos_estimados_payback, UPLOAD_FOLDER, run_id)
        caminho_grafico_comparado = salvar_grafico_mensal_comparado(mensal_gerada, consumo_fixo_mensal_exemplo, UPLOAD_FOLDER, run_id)

        nome_pdf = f"relatorio_mesh_3d_{run_id}.pdf"
        caminho_pdf = os.path.join(UPLOAD_FOLDER, nome_pdf)
        gerar_pdf_relatorio(
            caminho_pdf, total_potencia, energia_total_gerada, rendimento_especifico, pr_ajustado * 100, total_modulos, co2_ev,
            caminho_grafico_mensal, sombreamento_medio_percentual=0.0,
            caminho_grafico_payback=caminho_grafico_payback, caminho_grafico_comparado=caminho_grafico_comparado,
            investimento_total=investimento_estimado, receita_ano=receita_ano, payback_anos=payback, inversores_necessarios=qtd_inv
        )

        return jsonify({
            "sucesso": True,
            "total_modulos": total_modulos,
            "total_potencia": total_potencia,
            "investimento_estimado": round(investimento_estimado, 2),
            "energia_total": round(energia_total_gerada, 2),
            "rendimento_especifico": round(rendimento_especifico, 2),
            "pr_value": round(pr_ajustado * 100, 2),
            "co2_ev": round(co2_ev, 2),
            "receita_ano": round(receita_ano, 2),
            "payback": round(payback, 1) if payback != float('inf') else "N/A",
            "relatorio_pdf": nome_pdf,
            "inclination_deg": round(inclinação, 1),
            "azimuth_deg": round(azimute, 1)
        })
    except Exception as e:
        return jsonify({"erro": str(e)}), 500

@app.route('/processar_draw_livre', methods=['POST'])
@login_required
def processar_draw_livre():
    log_use('analise_draw','/processar_draw_livre')
    try:
        area_desenhada = float(request.form.get('area', 0) or 0)
        geojson_text = request.form.get('geojson', '')
        if area_desenhada <= 0:
            return jsonify({"erro": "A área desenhada é inválida ou igual a zero."}), 400
        if not geojson_text:
            return jsonify({"erro": "O polígono desenhado não foi enviado."}), 400

        mod_l = float(request.form.get('mod_l', 1.94))
        mod_w = float(request.form.get('mod_w', 0.99))
        espacamento = float(request.form.get('espacamento', 0.50))
        potencia = float(request.form.get('potencia', 0.585))
        preco_kit_base = float(request.form.get('preco_kit', 0) or 0)
        kwp_kit_base = float(request.form.get('kwp_kit', 1) or 1)

        recuo = float(request.form.get('recuo', 0) or 0)
        orientacao = _normalizar_orientacao(request.form.get('orientacao'))
        manual_text = request.form.get('modulos_manuais', '[]')
        try:
            manual_features = json.loads(manual_text) if manual_text else []
            if not isinstance(manual_features, list): manual_features = []
        except Exception:
            manual_features = []
        total_modulos = None
        try:   # mesmo otimizador da prévia: o número final bate com as placas vistas no mapa
            gj = json.loads(geojson_text)
            feats = gj.get('features') if isinstance(gj, dict) else gj
            gdf_draw = _validar_vetor(gpd.GeoDataFrame.from_features(feats, crs='EPSG:4326'))
            total_modulos = sum(len(otimizar_telhado(g, mod_l, mod_w, espacamento, recuo, orientacao=orientacao))
                                for g in gdf_draw.geometry)
            limite_qtd = int(float(request.form.get('quantidade_modulos', -1) or -1))
            if limite_qtd >= 0: total_modulos = min(total_modulos, limite_qtd)
            # Os módulos posicionados manualmente são contabilizados apenas se estiverem
            # inteiramente dentro de algum telhado do desenho recebido.
            for feat in manual_features:
                try:
                    geom_manual = shapely.geometry.shape(feat.get('geometry'))
                    if not geom_manual.is_empty and any(roof.buffer(1e-6).covers(geom_manual) for roof in gdf_draw.geometry):
                        total_modulos += 1
                except Exception:
                    continue
        except Exception:
            app.logger.exception('Falha ao otimizar o desenho livre; usando estimativa por área')
        if total_modulos is None:
            total_modulos = calcular_paineis_no_mesh_3d(area_desenhada, 0, mod_l, mod_w, espacamento)
        total_potencia = round(total_modulos * potencia, 2)
        pr_ajustado = PR_BASE
        energia_total_gerada = total_potencia * IRRADIANCIA_PADRAO_KWH_M2_ANO * pr_ajustado
        rendimento_especifico = energia_total_gerada / total_potencia if total_potencia > 0 else 0
        co2_ev = energia_total_gerada * CO2_EMISSION_FACTOR
        receita_ano = energia_total_gerada * TARIFA_ENERGIA_KWH
        if preco_kit_base > 0 and kwp_kit_base > 0:
            investimento_estimado = (total_potencia / kwp_kit_base) * preco_kit_base
        else:
            investimento_estimado = total_potencia * CUSTO_KWP_INSTALADO
        payback = investimento_estimado / receita_ano if receita_ano > 0 else float('inf')
        anos_estimados_payback = max(int(payback) + 5, 10) if payback != float('inf') else 10
        qtd_inv = math.ceil(total_modulos / MODULOS_POR_INVERSOR) if total_modulos > 0 else 0

        run_id = str(uuid.uuid4())[:8]
        mensal_gerada = {mes: energia_total_gerada * FRACAO_MENSAL_ENERGIA[mes] for mes in FRACAO_MENSAL_ENERGIA}
        consumo_fixo_mensal_exemplo = {mes: 300 for mes in FRACAO_MENSAL_ENERGIA}
        caminho_grafico_mensal = salvar_grafico_mensal(mensal_gerada, UPLOAD_FOLDER, run_id)
        caminho_grafico_payback = salvar_grafico_payback(investimento_estimado, receita_ano, anos_estimados_payback, UPLOAD_FOLDER, run_id)
        caminho_grafico_comparado = salvar_grafico_mensal_comparado(mensal_gerada, consumo_fixo_mensal_exemplo, UPLOAD_FOLDER, run_id)

        nome_geojson = f"desenho_livre_{run_id}.geojson"
        with open(os.path.join(UPLOAD_FOLDER, nome_geojson), 'w', encoding='utf-8') as f:
            json.dump(json.loads(geojson_text), f, ensure_ascii=False)

        nome_pdf = f"relatorio_draw_{run_id}.pdf"
        caminho_pdf = os.path.join(UPLOAD_FOLDER, nome_pdf)
        gerar_pdf_relatorio(
            caminho_pdf, total_potencia, energia_total_gerada, rendimento_especifico, pr_ajustado * 100, total_modulos, co2_ev,
            caminho_grafico_mensal, sombreamento_medio_percentual=0.0,
            caminho_grafico_payback=caminho_grafico_payback, caminho_grafico_comparado=caminho_grafico_comparado,
            investimento_total=investimento_estimado, receita_ano=receita_ano, payback_anos=payback, inversores_necessarios=qtd_inv
        )
        return jsonify({
            "sucesso": True, "arquivo": nome_geojson, "total_modulos": total_modulos,
            "total_potencia": total_potencia, "investimento_estimado": round(investimento_estimado, 2),
            "energia_total": round(energia_total_gerada, 2), "rendimento_especifico": round(rendimento_especifico, 2),
            "pr_value": round(pr_ajustado * 100, 2), "co2_ev": round(co2_ev, 2),
            "receita_ano": round(receita_ano, 2), "payback": round(payback, 1) if payback != float('inf') else "N/A",
            "relatorio_pdf": nome_pdf
        })
    except Exception as e:
        return jsonify({"erro": f"Falha no processamento do desenho: {str(e)}"}), 500

@app.route('/preview', methods=['POST'])
@login_required
def preview():
    log_use('preview_2d','/preview')
    if 'file' not in request.files:
        return jsonify({"erro": "Nenhum arquivo enviado"}), 400
        
    file = request.files['file']
    if file.filename == '':
        return jsonify({"erro": "Nenhum arquivo selecionado"}), 400

    safe_name = os.path.basename(file.filename)
    filepath = os.path.join(UPLOAD_FOLDER, f"preview_{uuid.uuid4().hex[:8]}_{safe_name}")
    file.save(filepath)
    tmpdir = None
    try:
        gdf, tmpdir = _abrir_vetor_upload(filepath)
        if gdf.crs is None:
            raise ValueError('O arquivo vetorial não possui CRS definido.')
        gdf_4326 = gdf.to_crs(epsg=4326)
        geojson_data = json.loads(gdf_4326.to_json())
        pid = uuid.uuid4().hex[:12]
        try:
            _prev_guardar(pid, _validar_vetor(gdf))   # guarda o telhado já em UTM para a prévia das placas
        except Exception:
            pid = None
        return jsonify({"sucesso": True, "geojson": geojson_data, "preview_id": pid})
    except Exception as e:
        return jsonify({"erro": f"Erro ao ler o arquivo espacial: {str(e)}"}), 500
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        try:
            os.remove(filepath)   # o arquivo da prévia não é mais necessário
        except OSError:
            pass

# =====================================================================
# PROCESSAMENTO SIG EM SEGUNDO PLANO (com progresso real)
# A requisição responde na hora com um job_id; a página consulta /processar_status/<job_id>.
# Assim nenhum timeout de proxy/servidor derruba a análise, e a tela mostra o andamento verdadeiro.
# O estado do job fica em arquivo JSON (funciona mesmo com mais de um worker do servidor).
# =====================================================================
JOBS_FOLDER = os.path.join(UPLOAD_FOLDER, '_jobs')
os.makedirs(JOBS_FOLDER, exist_ok=True)
_JOB_ID_RE = re.compile(r'^[0-9a-f]{16}$')
_JOB_LOCK = threading.Lock()
_MPL_LOCK = threading.Lock()
_JOB_SEM = threading.Semaphore(max(1, int(os.environ.get('SOLAJE_MAX_JOBS', '2'))))  # evita estourar a memória
JOB_SEM_BATIMENTO_S = 60      # sem sinal de vida por tanto tempo => job considerado interrompido
JOB_RETENCAO_S = 6 * 3600     # jobs antigos são apagados

def _job_path(job_id):
    return os.path.join(JOBS_FOLDER, f'{job_id}.json')

def _job_ler(job_id):
    try:
        with open(_job_path(job_id), 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None

def _job_atualizar(job_id, **campos):
    with _JOB_LOCK:
        job = _job_ler(job_id) or {}
        job.update(campos)
        job['atualizado_em'] = time.time()
        caminho = _job_path(job_id)
        tmp = f'{caminho}.{threading.get_ident()}.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(job, f, ensure_ascii=False)
        os.replace(tmp, caminho)   # gravação atômica: o leitor nunca vê arquivo pela metade

def _limpar_jobs_antigos():
    limite = time.time() - JOB_RETENCAO_S
    try:
        for nome in os.listdir(JOBS_FOLDER):
            caminho = os.path.join(JOBS_FOLDER, nome)
            if os.path.getmtime(caminho) < limite:
                os.remove(caminho)
    except OSError:
        pass

def _calcular_resultado_sig(gpkg_path, raster_path, run_id, P, etapa, progresso_telhados):
    info = {}
    tempos = {}
    _t_total = time.perf_counter()
    recuo_valor = P['recuo']
    resultado_path, telhados, modulos_gdf, total_modulos, total_potencia = executar_otimizacao(
        geopackage_path=gpkg_path,
        mod_l=P['mod_l'],
        mod_w=P['mod_w'],
        espacamento=P['espacamento'],
        recuo=recuo_valor,
        potencia=P['potencia'],
        raster_irradiancia_path=raster_path,
        progresso=progresso_telhados, info=info, tempos=tempos, orientacao=P.get('orientacao', 'auto')
    )
    # A barra de quantidade limita os módulos automáticos sem alterar o cálculo do máximo possível.
    limite_qtd = P.get('quantidade_modulos', -1)
    if limite_qtd is not None and int(limite_qtd) >= 0 and len(modulos_gdf) > int(limite_qtd):
        modulos_gdf = modulos_gdf.iloc[:int(limite_qtd)].copy()
        if 'id_telhado' in modulos_gdf.columns:
            contagens = modulos_gdf.groupby('id_telhado').size()
            telhados['num_modulos'] = [int(contagens.get(i, 0)) for i in telhados.index]
        else:
            telhados['num_modulos'] = 0
        telhados['pot_kWp'] = telhados['num_modulos'] * P['potencia']
        total_modulos = len(modulos_gdf)
        total_potencia = round(total_modulos * P['potencia'], 2)
    # Acrescenta módulos posicionados manualmente no mapa, preservando o CRS métrico do SIG.
    manual_features = P.get('modulos_manuais') or []
    if manual_features:
        try:
            manual_gdf = gpd.GeoDataFrame.from_features(manual_features, crs='EPSG:4326')
            manual_gdf = manual_gdf.set_geometry('geometry').to_crs(telhados.crs)
            manual_gdf = manual_gdf[manual_gdf.geometry.notna() & ~manual_gdf.geometry.is_empty].copy()
            if not manual_gdf.empty and not telhados.empty:
                # Valida contenção no servidor e associa cada módulo ao telhado correspondente.
                indices_validos, ids_telhado, alturas = [], [], []
                for midx, geom_manual in manual_gdf.geometry.items():
                    encontrado = None
                    for ridx, roof in telhados.geometry.items():
                        if roof.buffer(1e-6).covers(geom_manual):
                            encontrado = ridx; break
                    if encontrado is not None:
                        indices_validos.append(midx); ids_telhado.append(encontrado)
                        alturas.append(float(telhados.loc[encontrado].get('altura', 3.0) or 3.0))
                manual_gdf = manual_gdf.loc[indices_validos].copy()
                if not manual_gdf.empty:
                    manual_gdf['id_telhado'] = ids_telhado
                    manual_gdf['altura'] = alturas
                    modulos_gdf = gpd.GeoDataFrame(pd.concat([modulos_gdf, manual_gdf[['id_telhado','altura','geometry']]], ignore_index=True), geometry='geometry', crs=telhados.crs)
                    for ridx, n_manual_roof in pd.Series(ids_telhado).value_counts().items():
                        telhados.loc[ridx, 'num_modulos'] = int(telhados.loc[ridx, 'num_modulos']) + int(n_manual_roof)
                        telhados.loc[ridx, 'pot_kWp'] = float(telhados.loc[ridx, 'pot_kWp']) + int(n_manual_roof) * P['potencia']
                    n_manual = len(manual_gdf)
                    total_modulos += n_manual
                    total_potencia = round(total_potencia + n_manual * P['potencia'], 2)
                    # Atualiza também o GeoPackage final para que o download corresponda ao mapa e ao relatório.
                    telhados.to_file(resultado_path, layer='telhados_com_potencial', driver='GPKG', mode='w')
                    if not modulos_gdf.empty:
                        modulos_gdf.to_file(resultado_path, layer='modulos_encaixados', driver='GPKG', mode='a')
        except Exception:
            app.logger.exception('Não foi possível incorporar todos os módulos manuais no resultado SIG')
    
    preco_kit_base = P['preco_kit']
    kwp_kit_base = P['kwp_kit']
    
    if raster_path and "irr_kwh_m2" in telhados.columns:
        irradiancia_telhados = telhados["irr_kwh_m2"]
    else:
        irradiancia_telhados = IRRADIANCIA_PADRAO_KWH_M2_ANO

    fator_reducao_sombreamento = 1.0
    sombreamento_medio_percentual = 0.0
    if raster_path and "_median" in telhados.columns:
        telhados['_median'] = telhados['_median'].fillna(255.0) 
        perda_por_sombreamento_individual = telhados["_median"].apply(calcular_sombreamento_compensado)
        sombreamento_medio_percentual = perda_por_sombreamento_individual.mean()
        fator_reducao_sombreamento = (100 - sombreamento_medio_percentual) / 100.0

    etapa('Calculando geração, custos e payback...', 82)
    energia_total_gerada = (telhados["pot_kWp"] * irradiancia_telhados * PR_BASE * fator_reducao_sombreamento).sum()
    rendimento_especifico = energia_total_gerada / total_potencia if total_potencia > 0 else 0
    pr_value = PR_BASE * fator_reducao_sombreamento * 100
    co2_ev = energia_total_gerada * CO2_EMISSION_FACTOR
    receita_ano = energia_total_gerada * TARIFA_ENERGIA_KWH 
    
    if preco_kit_base > 0 and kwp_kit_base > 0:
        investimento_estimado = (total_potencia / kwp_kit_base) * preco_kit_base
    else:
        investimento_estimado = total_potencia * CUSTO_KWP_INSTALADO

    payback = investimento_estimado / receita_ano if receita_ano > 0 else float('inf')
    anos_estimados_payback = max(int(payback) + 5, 10) if payback != float('inf') else 10
    qtd_inv = math.ceil(total_modulos / MODULOS_POR_INVERSOR) if total_modulos > 0 else 0

    mensal_gerada = {mes: energia_total_gerada * FRACAO_MENSAL_ENERGIA[mes] for mes in FRACAO_MENSAL_ENERGIA}
    consumo_fixo_mensal_exemplo = {mes: 300 for mes in FRACAO_MENSAL_ENERGIA}
    
    etapa('Gerando gráficos e relatório em PDF...', 88)
    with _MPL_LOCK, cronometrar(tempos, '6_graficos_matplotlib'):   # matplotlib/pyplot não é thread-safe
        caminho_grafico_mensal = salvar_grafico_mensal(mensal_gerada, UPLOAD_FOLDER, run_id)
        caminho_grafico_payback = salvar_grafico_payback(investimento_estimado, receita_ano, anos_estimados_payback, UPLOAD_FOLDER, run_id)
        caminho_grafico_comparado = salvar_grafico_mensal_comparado(mensal_gerada, consumo_fixo_mensal_exemplo, UPLOAD_FOLDER, run_id)
    
    nome_pdf = f"relatorio_tecnico_{run_id}.pdf"
    caminho_pdf = os.path.join(UPLOAD_FOLDER, nome_pdf)
    with cronometrar(tempos, '7_pdf_reportlab'):
      gerar_pdf_relatorio(
        caminho_pdf, total_potencia, energia_total_gerada, rendimento_especifico, pr_value, total_modulos, co2_ev,
        caminho_grafico_mensal, sombreamento_medio_percentual=sombreamento_medio_percentual,
        caminho_grafico_payback=caminho_grafico_payback, caminho_grafico_comparado=caminho_grafico_comparado,
        investimento_total=investimento_estimado, receita_ano=receita_ano, payback_anos=payback, inversores_necessarios=qtd_inv
    )

    etapa('Gerando o mapa interativo...', 94)
    nome_mapa = f"mapa_interativo_{run_id}.html"
    caminho_mapa = os.path.join(UPLOAD_FOLDER, nome_mapa)
    with cronometrar(tempos, '8_mapa_interativo_html'):
        gerar_mapa_interativo_html(telhados, modulos_gdf, caminho_mapa)

    etapa('Preparando a visualização dos resultados...', 97)
    _t_geo = time.perf_counter()
    # CORREÇÃO CRÍTICA DA AUDITORIA: Converte GeoDataFrames para GeoJSON WGS84 para exibição na página
    telhados_4326 = telhados.to_crs(epsg=4326).copy()
    if "irr_kwh_m2" not in telhados_4326.columns:
        telhados_4326["irr_kwh_m2"] = IRRADIANCIA_PADRAO_KWH_M2_ANO
    if "_median" in telhados_4326.columns:
        telhados_4326["sombreamento_percent"] = telhados_4326["_median"].fillna(255.0).apply(calcular_sombreamento_compensado)
    else:
        telhados_4326["sombreamento_percent"] = 0.0
        
    telhados_4326["energia_estim_kwh"] = (
        telhados_4326["pot_kWp"] * telhados_4326["irr_kwh_m2"] * PR_BASE * (1 - telhados_4326["sombreamento_percent"] / 100)
    ).fillna(0)
    telhados_4326["co2_ev_kg"] = telhados_4326["energia_estim_kwh"] * CO2_EMISSION_FACTOR
    if "altura" not in telhados_4326.columns:
        telhados_4326["altura"] = 3.0
    telhados_4326["altura"] = telhados_4326["altura"].fillna(3.0)

    modulos_4326 = modulos_gdf.to_crs(epsg=4326).copy() if not modulos_gdf.empty else None
    if modulos_4326 is not None and not modulos_4326.empty:
        alt_map = telhados_4326["altura"].to_dict()
        modulos_4326["altura"] = modulos_4326["id_telhado"].map(alt_map).fillna(3.0) if "id_telhado" in modulos_4326.columns else 3.0

    geojson_predios = json.loads(telhados_4326.to_json())
    geojson_placas = json.loads(modulos_4326.to_json()) if modulos_4326 is not None and not modulos_4326.empty else None
    tempos['9_reproj_e_geojson'] = round(time.perf_counter() - _t_geo, 3)
    app.logger.warning('[TEMPO] %-28s %8.2f s', '9_reproj_e_geojson', tempos['9_reproj_e_geojson'])
    tempos['0_total'] = round(time.perf_counter() - _t_total, 3)
    app.logger.warning('[TEMPO] RESUMO (total %.1f s):\n%s', tempos['0_total'], _resumo_tempos(tempos))

    aviso = None
    if info.get('telhados_modo_rapido'):
        aviso = (f"Para não demorar demais, {info['telhados_modo_rapido']} de {info['total_telhados']} telhados "
                 "foram otimizados em modo rápido; o total de módulos pode ficar alguns por cento abaixo do máximo possível.")

    return {
        "sucesso": True,
        "status": "done",
        "aviso": aviso,
        "arquivo": os.path.basename(resultado_path),
        "total_modulos": total_modulos,
        "total_potencia": round(total_potencia, 2),
        "investimento_estimado": round(investimento_estimado, 2),
        "energia_total": round(energia_total_gerada, 2),
        "rendimento_especifico": round(rendimento_especifico, 2),
        "pr_value": round(pr_value, 2),
        "co2_ev": round(co2_ev, 2),
        "receita_ano": round(receita_ano, 2),
        "payback": round(payback, 1) if payback != float('inf') else "N/A",
        "relatorio_pdf": nome_pdf,
        "mapa_html": nome_mapa,
        "tempos_s": tempos,
        "geojson_predios": geojson_predios,
        "geojson_placas": geojson_placas
    }


def _rodar_job_sig(job_id, gpkg_path, raster_path, run_id, P):
    parar = threading.Event()

    def batimento():          # sinal de vida: se o processo for morto (ex.: falta de memória), ele para
        while not parar.wait(5):
            try:
                _job_atualizar(job_id)
            except Exception:
                pass
    threading.Thread(target=batimento, daemon=True).start()

    def etapa(texto, pct):
        _job_atualizar(job_id, etapa=texto, progresso=pct)

    def progresso_telhados(feitos, total):
        pct = 5 + int(75 * feitos / max(total, 1))
        _job_atualizar(job_id, etapa=f'Posicionando os módulos nos telhados ({feitos}/{total})...',
                       feitos=feitos, total=total, progresso=pct)
    try:
        _job_atualizar(job_id, status='queued', etapa='Na fila de processamento...', progresso=0)
        with _JOB_SEM:
            _job_atualizar(job_id, status='running', etapa='Lendo os telhados do arquivo...', progresso=3)
            resultado = _calcular_resultado_sig(gpkg_path, raster_path, run_id, P, etapa, progresso_telhados)
        _job_atualizar(job_id, status='done', etapa='Concluído', progresso=100, resultado=resultado)
    except Exception as e:
        app.logger.exception('Falha no job SIG %s', job_id)
        _job_atualizar(job_id, status='error', erro=f'Falha no processamento SIG: {e}')
    finally:
        parar.set()

# =====================================================================
# PRÉVIA DAS PLACAS SOBRE O TELHADO (usa o mesmo otimizador, em modo rápido)
# =====================================================================
_PREV_CACHE = {}
_PREV_LOCK = threading.Lock()
_PREV_SEM = threading.Semaphore(2)

def _prev_guardar(chave, gdf):
    with _PREV_LOCK:
        _PREV_CACHE[chave] = gdf
        while len(_PREV_CACHE) > 2:        # poucos itens: economiza memória
            _PREV_CACHE.pop(next(iter(_PREV_CACHE)))

PREVIA_LOTE_S = float(os.environ.get('SOLAJE_PREVIA_LOTE_S', '3.5'))             # segundos de cálculo por requisição
PREVIA_MAX_MODULOS = int(os.environ.get('SOLAJE_PREVIA_MAX_MODULOS', '80000'))    # proteção do navegador (só da prévia)

def _modulos_geojson(mods, alts, crs):
    """FeatureCollection compacta (7 casas decimais ~ 1 cm) para a prévia não pesar no celular."""
    if not mods:
        return {'type': 'FeatureCollection', 'features': []}
    g = gpd.GeoSeries(mods, crs=crs).to_crs(epsg=4326)
    feats = [{'type': 'Feature', 'properties': {'altura': a},
              'geometry': {'type': 'Polygon',
                           'coordinates': [[[round(x, 7), round(y, 7)] for x, y in p.exterior.coords]]}}
             for p, a in zip(g.values, alts)]
    return {'type': 'FeatureCollection', 'features': feats}

@app.route('/preview_modulos', methods=['POST'])
@login_required
def preview_modulos():
    """Prévia das placas EM LOTES: cada chamada calcula telhados a partir de `inicio` até esgotar PREVIA_LOTE_S
    e devolve `proximo` (índice do próximo telhado, ou null quando acabou). O front repete até `proximo == null`,
    então TODOS os telhados recebem placas, sem estourar timeout do servidor/proxy."""
    d = request.get_json(silent=True) or {}
    try:
        mod_l = float(d.get('mod_l')); mod_w = float(d.get('mod_w'))
        esp = float(d.get('espacamento') or 0); recuo = float(d.get('recuo') or 0); pot = float(d.get('potencia') or 0)
        inicio = max(0, int(d.get('inicio') or 0)); ja = max(0, int(d.get('ja') or 0))
    except (TypeError, ValueError):
        return jsonify({'erro': 'Parâmetros inválidos.'}), 400
    if mod_l <= 0 or mod_w <= 0 or esp < 0 or recuo < 0:
        return jsonify({'erro': 'Parâmetros inválidos.'}), 400
    with _PREV_LOCK:
        gdf = _PREV_CACHE.get(d.get('preview_id'))
        orientacao = _normalizar_orientacao(d.get('orientacao'))
    try:
        novo_id = None
        if gdf is None:
            gj = d.get('geojson')
            if not gj:
                return jsonify({'erro': 'Envie o arquivo novamente para ver a prévia.'}), 404
            feats = gj.get('features') if isinstance(gj, dict) else gj
            gdf = _validar_vetor(gpd.GeoDataFrame.from_features(feats, crs='EPSG:4326'))
            if len(gdf) > 25:                      # arquivo grande: guarda para os próximos lotes não reprocessarem o GeoJSON
                novo_id = uuid.uuid4().hex[:12]
                _prev_guardar(novo_id, gdf)
        geoms = list(gdf.geometry.values)
        total = len(geoms)
        alturas = [3.0] * total
        if 'altura' in gdf.columns:
            for i, a in enumerate(gdf['altura'].tolist()):
                try:
                    alturas[i] = float(a) if a == a else 3.0
                except (TypeError, ValueError):
                    pass
        passos = 2 if total <= 20 else 1
        mods = []; alts = []; parcial = False; idx = inicio
        with _PREV_SEM:
            ini = time.monotonic()
            while idx < total:
                if idx > inicio and time.monotonic() - ini > PREVIA_LOTE_S:
                    break                           # fim do lote; o front pede o resto com inicio=idx
                if ja + len(mods) > PREVIA_MAX_MODULOS:
                    parcial = True; idx = total     # só a PRÉVIA é limitada; a análise final usa todos os telhados
                    break
                ms = otimizar_telhado(geoms[idx], mod_l, mod_w, esp, recuo, offset_steps=passos, orientacao=orientacao)
                mods.extend(ms); alts.extend([alturas[idx]] * len(ms))
                idx += 1
        return jsonify({'sucesso': True, 'geojson': _modulos_geojson(mods, alts, gdf.crs),
                        'total_modulos': len(mods), 'potencia_kwp': round(len(mods) * pot, 2),
                        'parcial': parcial, 'proximo': idx if idx < total else None,
                        'total_telhados': total, 'preview_id': novo_id})
    except Exception as e:
        app.logger.exception('Falha na prévia de módulos')
        return jsonify({'erro': f'Não foi possível calcular a prévia: {e}'}), 500

@app.route('/processar', methods=['POST'])
@login_required
def processar():
    log_use('analise_2d','/processar')
    if 'gpkg' not in request.files:
        return jsonify({"erro": "Nenhum arquivo vetorial enviado"}), 400

    file_gpkg = request.files['gpkg']
    if file_gpkg.filename == '':
        return jsonify({"erro": "Nenhum arquivo vetorial selecionado"}), 400

    try:
        P = {
            'recuo': float(request.form.get('recuo', 0) or 0),
            'mod_l': float(request.form.get('mod_l', 1.94)),
            'mod_w': float(request.form.get('mod_w', 0.99)),
            'espacamento': float(request.form.get('espacamento', 0.50)),
            'potencia': float(request.form.get('potencia', 0.585)),
            'preco_kit': float(request.form.get('preco_kit', 0) or 0),
            'kwp_kit': float(request.form.get('kwp_kit', 1) or 1),
            'orientacao': _normalizar_orientacao(request.form.get('orientacao')),
            'modulos_manuais': json.loads(request.form.get('modulos_manuais', '[]') or '[]'),
            'quantidade_modulos': int(float(request.form.get('quantidade_modulos', -1) or -1)),
        }
    except ValueError:
        return jsonify({"erro": "Parâmetros numéricos inválidos. Revise comprimento, largura, potência, espaçamento e recuo."}), 400
    if P['mod_l'] <= 0 or P['mod_w'] <= 0 or P['espacamento'] < 0 or P['recuo'] < 0:
        return jsonify({"erro": "Dimensões do módulo devem ser maiores que zero; espaçamento e recuo não podem ser negativos."}), 400

    run_id = str(uuid.uuid4())[:8]
    nome_seguro = os.path.basename(file_gpkg.filename)
    gpkg_path = os.path.join(UPLOAD_FOLDER, f"input_{run_id}_{nome_seguro}")
    file_gpkg.save(gpkg_path)

    raster_path = None
    if 'raster' in request.files and request.files['raster'].filename != '':
        file_raster = request.files['raster']
        raster_path = os.path.join(UPLOAD_FOLDER, f"input_{run_id}_{os.path.basename(file_raster.filename)}")
        file_raster.save(raster_path)

    _limpar_jobs_antigos()
    job_id = uuid.uuid4().hex[:16]
    _job_atualizar(job_id, status='queued', etapa='Enviando para processamento...', progresso=0,
                   user_id=session.get('user_id'), iniciado_em=time.time())
    threading.Thread(target=_rodar_job_sig, args=(job_id, gpkg_path, raster_path, run_id, P), daemon=True).start()
    return jsonify({"aceito": True, "job_id": job_id}), 202

@app.route('/processar_status/<job_id>')
@login_required
def processar_status(job_id):
    if not _JOB_ID_RE.match(job_id):
        return jsonify({"status": "error", "erro": "Identificador de processamento inválido."}), 400
    job = _job_ler(job_id)
    if not job:
        return jsonify({"status": "error", "erro": "Processamento não encontrado (o servidor pode ter reiniciado). Envie o arquivo novamente."}), 404
    if job.get('user_id') != session.get('user_id'):
        return jsonify({"status": "error", "erro": "Acesso negado a este processamento."}), 403

    status = job.get('status')
    if status == 'done':
        return jsonify(job['resultado'])
    if status == 'error':
        return jsonify({"status": "error", "erro": job.get('erro', 'Falha no processamento.')})
    if time.time() - job.get('atualizado_em', 0) > JOB_SEM_BATIMENTO_S:
        return jsonify({"status": "error", "erro": "O processamento foi interrompido no servidor (provável falta de memória ou reinício). Tente novamente; se persistir, reduza o número de telhados do arquivo ou aumente a memória do servidor."})
    return jsonify({
        "status": status, "etapa": job.get('etapa'), "progresso": job.get('progresso', 0),
        "feitos": job.get('feitos'), "total": job.get('total'),
        "decorrido": int(time.time() - job.get('iniciado_em', time.time())),
    })

if __name__ == '__main__':
    app.run(debug=True)
