from ttkthemes import ThemedTk
from tkinter import filedialog, messagebox
from tkinter import DoubleVar
from tkinter import ttk
import tkinter as tk
import os
import webbrowser
import matplotlib.pyplot as plt
import pandas as pd # Importar pandas para pd.Series
from backend_otimizador import executar_otimizacao
import folium
from branca.colormap import LinearColormap
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
import geopandas as gpd
import math

# --- Constantes de Configuração ---
# Custos e parâmetros médios para o cálculo financeiro (valores médios para Salvador, BA em Julho de 2025)
TARIFA_ENERGIA_KWH = 0.74  # R$ por kWh (tarifa de energia média em Salvador, Bahia)
CO2_EMISSION_FACTOR = 0.38  # kg CO2 por kWh (fator de emissão de CO2 no Brasil, média de fontes renováveis vs fósseis)
CUSTO_KWP_INSTALADO = 3500  # R$ por kWp (custo médio de instalação do sistema fotovoltaico, incluindo módulos, inversor, estrutura, instalação e homologação)

# Parâmetros do kit de 5 módulos (para cálculo proporcional de custos adicionais, com base em kits típicos de mercado)
CUSTO_MODULO_UNITARIO = 750  # R$ por módulo (Ex: Módulo de 585 Wp)
CUSTO_INVERSOR_UNITARIO = 2800  # R$ por inversor (Ex: Inversor Growatt 3kW)
CUSTO_ESTRUTURA_KIT_5 = 179.19 # Custo de estrutura para 5 módulos
CUSTO_CABO_KIT_5 = 290.19    # Custo de cabo solar (25m preto + 25m vermelho) para 5 módulos
CUSTO_CONECTORES_KIT_5 = 34.91 # Custo de conectores MC4 (2 kits) para 5 módulos
MODULOS_POR_INVERSOR = 7 # Quantidade de módulos que um inversor de 3kW geralmente suporta de forma otimizada

# Fator de atenuação do sombreamento:
# Um valor entre 0.0 e 1.0. Reduz o impacto percentual da sombra na perda de energia real.
# Ex: 0.75 significa que 100% de sombreamento (no raster de irradiação) resulta em 75% de perda de RENDIMENTO (energia gerada).
# AJUSTE ESTE VALOR PARA MENOR SE ACHAR QUE O SOMBREADO AFETA MENOS A PRODUÇÃO REAL.
FATOR_ATENUACAO_SOMBREAMENTO = 0.75 # <<< Você pode tentar diminuir este valor para algo como 0.50 ou 0.40 para obter um PR final mais alto.

# Fração de energia gerada mensalmente (baseado em dados de irradiação solar média ao longo do ano para regiões típicas do Brasil)
FRACAO_MENSAL_ENERGIA = {
    "Jan": 0.088, "Fev": 0.087, "Mar": 0.083, "Abr": 0.077,
    "Mai": 0.074, "Jun": 0.074, "Jul": 0.074, "Ago": 0.083,
    "Set": 0.090, "Out": 0.092, "Nov": 0.090, "Dez": 0.088
}
IRRADIANCIA_PADRAO_KWH_M2_ANO = 1800 # Irradiância solar padrão em kWh/m²/ano para cálculo se raster não disponível
PR_BASE = 0.80 # Performance Ratio base que já considera perdas típicas (temperatura, sujeira, etc.)

# --- Funções auxiliares ---

def calcular_sombreamento_compensado(median_value):
    """
    Calcula a perda percentual de rendimento (produção de energia) devido ao sombreamento
    a partir de um valor mediano do raster, onde 255 (ou 254.997) significa 0% de perda
    (sem sombra) e 0 significa 100% de perda (totalmente sombreado).

    Aplica um fator de atenuação para simular o impacto real na geração de energia,
    considerando que a perda de energia nem sempre é 1:1 com a intensidade da sombra.

    Args:
        median_value (float or array-like): O valor(es) mediano(s) de sombreamento de 0 a 255.

    Returns:
        float or array-like: O percentual de perda de rendimento (produção de energia)
                             devido ao sombreamento (0-100%).
    """
    # Converter o valor do raster para uma proporção de sombra de 0 (sem sombra) a 1 (sombra total)
    # Usamos 255.0 para garantir divisão float e lidar com o 254.997 de forma robusta
    proporcao_sombra = (255.0 - median_value) / 255.0

    # Aplica o fator de atenuação definido nas constantes globais
    perda_percentual_real = proporcao_sombra * FATOR_ATENUACAO_SOMBREAMENTO * 100

    # Garantir que o valor esteja entre 0 e 100
    return max(0.0, min(100.0, perda_percentual_real))

def salvar_grafico_mensal(dados_mensal: dict, pasta_saida: str) -> str:
    """
    Salva um gráfico de barras da energia mensal estimada.
    """
    meses = list(dados_mensal.keys())
    valores = list(dados_mensal.values())
    plt.figure(figsize=(8, 4))
    plt.bar(meses, valores, color='orange')
    plt.title('Energia Mensal Estimada (kWh)')
    plt.ylabel('kWh')
    plt.grid(axis='y')
    caminho_arquivo = os.path.join(pasta_saida, 'grafico_energia_mensal.png')
    plt.savefig(caminho_arquivo)
    plt.close()
    return caminho_arquivo

def salvar_grafico_mensal_comparado(mensal_gerada: dict, mensal_consumo: dict, pasta_saida: str) -> str:
    """
    Salva um gráfico de barras da energia mensal gerada comparada ao consumo fixo.
    """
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
    caminho_arquivo = os.path.join(pasta_saida, 'grafico_mensal_comparado.png')
    plt.savefig(caminho_arquivo)
    plt.close()
    return caminho_arquivo

def salvar_grafico_payback(investimento: float, receita_ano: float, anos_estimados: int, pasta_saida: str) -> str:
    """
    Salva um gráfico de fluxo de caixa acumulado para visualização do payback.
    """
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
    caminho_arquivo = os.path.join(pasta_saida, 'grafico_payback.png')
    plt.savefig(caminho_arquivo)
    plt.close()
    return caminho_arquivo

def gerar_pdf_relatorio(caminho_pdf: str, total_pot: float, energia_total: float,
                        rendimento_especifico: float, pr_value: float, total_mod: int,
                        co2_ev: float, caminho_grafico_mensal: str, sombreamento_medio_percentual: float = None,
                        caminho_grafico_payback: str = None, caminho_grafico_comparado: str = None,
                        investimento_total: float = None, receita_ano: float = None, # <<< CORRIGIDO: de receita_anual para receita_ano
                        payback_anos: float = None, inversores_necessarios: int = None):
    """
    Gera um relatório técnico em formato PDF com os resultados da otimização.
    """
    c = canvas.Canvas(caminho_pdf, pagesize=A4)
    largura, altura = A4
    c.setFont("Helvetica-Bold", 14)
    c.drawString(2*cm, altura - 2*cm, "Relatório Técnico do Sistema Fotovoltaico")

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
    
    text_lines.append(f"CO₂ evitado: {co2_ev:,.0f} kg/ano")
    
    if investimento_total is not None:
        text_lines.append(f"Investimento estimado: R$ {investimento_total:,.2f}")
    if receita_ano is not None: # <<< CORRIGIDO: de receita_anual para receita_ano
        text_lines.append(f"Receita anual estimada: R$ {receita_ano:,.2f}") # <<< CORRIGIDO: de receita_anual para receita_ano
    if payback_anos is not None and payback_anos != float('inf'):
        text_lines.append(f"Payback estimado: {payback_anos:.1f} anos")
    elif payback_anos == float('inf'):
        text_lines.append("Payback estimado: Não aplicável (receita anual zero)")
    if inversores_necessarios is not None:
        text_lines.append(f"Inversores necessários: {inversores_necessarios}")

    text_y = altura - 3*cm
    for linha in text_lines:
        c.drawString(2*cm, text_y, linha)
        text_y -= 0.8*cm # Ajusta o espaçamento entre as linhas

    # Adiciona o gráfico de energia mensal
    if os.path.exists(caminho_grafico_mensal):
        c.drawImage(ImageReader(caminho_grafico_mensal), 2*cm, text_y - 8*cm, width=16*cm, height=8*cm)
    text_y -= 9*cm

    # Adiciona o gráfico comparativo, se houver
    if caminho_grafico_comparado and os.path.exists(caminho_grafico_comparado):
        c.drawImage(ImageReader(caminho_grafico_comparado), 2*cm, text_y - 8*cm, width=16*cm, height=8*cm)
        text_y -= 9*cm

    # Adiciona o gráfico de payback em uma nova página, se houver
    if caminho_grafico_payback and os.path.exists(caminho_grafico_payback):
        c.showPage()
        c.setFont("Helvetica-Bold", 14)
        c.drawString(2*cm, altura - 2*cm, "Gráfico de Payback")
        c.drawImage(ImageReader(caminho_grafico_payback), 2*cm, altura - 15*cm, width=16*cm, height=8*cm)
    
    c.save()

def exibir_mapa_interativo(telhados: gpd.GeoDataFrame, modulos: gpd.GeoDataFrame):
    """
    Cria e exibe um mapa interativo com os telhados e módulos fotovoltaicos.

    Args:
        telhados (gpd.GeoDataFrame): GeoDataFrame contendo os polígonos dos telhados com atributos calculados.
        modulos (gpd.GeoDataFrame): GeoDataFrame contendo os polígonos dos módulos.
    """
    # Projeta para WGS84 para visualização em Folium
    telhados_wgs84 = telhados.to_crs(epsg=4326)
    modulos_wgs84 = modulos.to_crs(epsg=4326)

    # Calcula o centroide para centralizar o mapa. Garante que haja telhados para calcular o centroide.
    if telhados_wgs84.empty:
        messagebox.showwarning("Mapa Vazio", "Nenhum telhado encontrado para exibir no mapa.")
        return
    centroide = telhados_wgs84.geometry.centroid.iloc[0]

    # Garante que 'irr_kwh_m2' exista ou adicione um valor padrão para o colormap e cálculos
    if "irr_kwh_m2" not in telhados_wgs84.columns:
        telhados_wgs84["irr_kwh_m2"] = IRRADIANCIA_PADRAO_KWH_M2_ANO # Adiciona coluna padrão se não existir nos dados

    # Sombreamento percentual: Usa a função aprimorada calcular_sombreamento_compensado
    if "_median" in telhados_wgs84.columns:
        # Preenche NaN com 255.0 (sem sombreamento) antes de aplicar a função
        telhados_wgs84["sombreamento_percent"] = telhados_wgs84["_median"].fillna(255.0).apply(calcular_sombreamento_compensado)
    else:
        telhados_wgs84["sombreamento_percent"] = 0.0

    # Calcula a energia estimada ANTES de aplicar o sombreamento para o tooltip
    # PR_BASE é aplicado aqui para representar as perdas típicas
    energia_bruta_estim_kwh_com_pr_base = telhados_wgs84["pot_kWp"] * telhados_wgs84["irr_kwh_m2"] * PR_BASE
    
    # Aplica a perda por sombreamento na energia bruta para obter a energia final no tooltip
    # Note que a coluna "sombreamento_percent" já está em porcentagem (0-100), então dividimos por 100
    telhados_wgs84["energia_estim_kwh"] = energia_bruta_estim_kwh_com_pr_base * (1 - telhados_wgs84["sombreamento_percent"] / 100)
    telhados_wgs84["energia_estim_kwh"] = telhados_wgs84["energia_estim_kwh"].fillna(0) # Trata NaN se houver

    # O PR exibido no tooltip dos telhados deve ser o PR ajustado, não o base.
    # O PR ajustado reflete as perdas base + perdas por sombreamento.
    # Adicionar uma pequena constante ao denominador para evitar divisão por zero se irradiação for 0
    divisor_pr = telhados_wgs84["pot_kWp"] * telhados_wgs84["irr_kwh_m2"]
    telhados_wgs84["pr_ajustado_percent"] = (telhados_wgs84["energia_estim_kwh"] / divisor_pr.replace(0, 1e-9)) * 100
    telhados_wgs84.loc[divisor_pr == 0, "pr_ajustado_percent"] = 0 # Define PR como 0 se potência ou irradiação for 0


    telhados_wgs84["co2_ev_kg"] = telhados_wgs84["energia_estim_kwh"] * CO2_EMISSION_FACTOR

    # Adiciona custos detalhados para o tooltip, usando as constantes globais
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
        telhados_wgs84["custo_modulos"] +
        telhados_wgs84["custo_inversores"] +
        telhados_wgs84["custo_estrutura"] +
        telhados_wgs84["custo_cabo"] +
        telhados_wgs84["custo_conectores"]
    )

    # Configurações do mapa e colormap
    cores = ["#000004", "#2c115f", "#721f81", "#b63679", "#f1605d", "#feb078", "#fcfdbf"]
    valores_colormap = telhados_wgs84["irr_kwh_m2"]
    
    # Lida com o caso de valores_colormap ser constante (todos iguais), o que causaria erro no colormap
    if valores_colormap.min() == valores_colormap.max():
        vmin_cmap = valores_colormap.min() * 0.9 if valores_colormap.min() > 0 else 0
        vmax_cmap = valores_colormap.max() * 1.1 if valores_colormap.max() > 0 else 1 # Garante vmax > vmin para colormap
        if vmin_cmap == vmax_cmap: # Evita divisão por zero se o valor for 0 ou constante e pequeno
             vmin_cmap = 0
             vmax_cmap = 1 if valores_colormap.max() == 0 else valores_colormap.max() * 1.1
    else:
        vmin_cmap = valores_colormap.min()
        vmax_cmap = valores_colormap.max()

    colormap = LinearColormap(colors=cores, vmin=vmin_cmap, vmax=vmax_cmap, caption="Irradiância (kWh/m²/ano)")

    mapa = folium.Map(location=[centroide.y, centroide.x], zoom_start=19, tiles="CartoDB positron")

    def estilo_telhado(feature):
        valor = feature['properties'].get("irr_kwh_m2") # Usa a irradiância para colorir
        # Garante que o valor esteja dentro dos limites do colormap
        if valor is None: valor = IRRADIANCIA_PADRAO_KWH_M2_ANO # Fallback
        if valor < vmin_cmap: valor = vmin_cmap
        if valor > vmax_cmap: valor = vmax_cmap
        
        return {
            "fillColor": colormap(valor),
            "color": "black",
            "weight": 1,
            "fillOpacity": 0.6
        }

    tooltip_fields = [
        "pot_kWp", "irr_kwh_m2", "energia_estim_kwh", "pr_ajustado_percent", "co2_ev_kg",
        "sombreamento_percent", "num_modulos", "num_inversores", "custo_modulos", "custo_inversores",
        "custo_estrutura", "custo_cabo", "custo_conectores", "custo_total"
    ]
    tooltip_aliases = [
        "Potência Instalada (kWp):", "Irradiância (kWh/m²/ano):", "Energia Estimada (kWh/ano):",
        "PR Ajustado (%):", "CO₂ Evitado (kg/ano):",
        "Perda de Rendimento por Sombreamento (%):",
        "Número de Módulos:", "Número de Inversores:", "Custo com Módulos (R$):", "Custo com Inversores (R$):",
        "Custo com Estrutura (R$):", "Custo com Cabos (R$):", "Custo com Conectores (R$):", "Custo Total (R$):"
    ]

    folium.GeoJson(
        telhados_wgs84,
        name="Telhados",
        style_function=estilo_telhado,
        tooltip=folium.GeoJsonTooltip(
            fields=tooltip_fields,
            aliases=tooltip_aliases,
            localize=True,
            labels=True,
            sticky=True,
            fmt={ # Formatação para os tooltips
                "pot_kWp": "{:.2f}",
                "irr_kwh_m2": "{:.0f}",
                "energia_estim_kwh": "{:,.0f}",
                "pr_ajustado_percent": "{:.1f}",
                "co2_ev_kg": "{:,.0f}",
                "sombreamento_percent": "{:.1f}",
                "num_modulos": "{:d}",
                "num_inversores": "{:d}",
                "custo_modulos": "R$ {:,.2f}",
                "custo_inversores": "R$ {:,.2f}",
                "custo_estrutura": "R$ {:,.2f}",
                "custo_cabo": "R$ {:,.2f}",
                "custo_conectores": "R$ {:,.2f}",
                "custo_total": "R$ {:,.2f}"
            }
        )
    ).add_to(mapa)

    folium.GeoJson(
        modulos_wgs84,
        name="Módulos",
        style_function=lambda x: {"fillColor": "#ffaa00", "color": "#444", "weight": 0.5, "fillOpacity": 0.7}
    ).add_to(mapa)

    colormap.add_to(mapa)
    folium.LayerControl().add_to(mapa) # Permite ligar/desligar camadas no mapa

    output_html = "mapa_visualizacao.html"
    mapa.save(output_html)
    webbrowser.open(output_html)

# --- Interface Tkinter ---

def selecionar_arquivo_gpkg():
    """Abre uma caixa de diálogo para o usuário selecionar um arquivo GeoPackage."""
    caminho = filedialog.askopenfilename(filetypes=[("GeoPackage", "*.gpkg")])
    if caminho:
        entry_gpkg.delete(0, tk.END)
        entry_gpkg.insert(0, caminho)

def selecionar_raster():
    """Abre uma caixa de diálogo para o usuário selecionar um arquivo raster (TIFF)."""
    caminho = filedialog.askopenfilename(filetypes=[("Raster TIFF", "*.tif"), ("Todos os arquivos", "*.*")])
    if caminho:
        entry_raster.delete(0, tk.END)
        entry_raster.insert(0, caminho)

def rodar_otimizacao():
    """
    Executa a otimização fotovoltaica, calcula métricas, gera gráficos e relatórios.
    Lida com a validação de entrada e exibição de resultados/erros.
    """
    gpkg_path = entry_gpkg.get()
    raster_path = entry_raster.get()
    camada = entry_camada.get()

    # --- Validação de Entradas ---
    if not gpkg_path or not os.path.exists(gpkg_path):
        messagebox.showerror("Erro de Entrada", "Por favor, selecione um arquivo GeoPackage válido.")
        return

    if raster_path and not os.path.exists(raster_path):
        messagebox.showerror("Erro de Entrada", "O arquivo raster selecionado não existe.")
        return
    
    if not camada:
        messagebox.showerror("Erro de Entrada", "O nome da camada dos telhados não pode ser vazio.")
        return

    # Inicializa variáveis para garantir que sempre existam, mesmo em caso de erro ou sem dados
    energia_total_gerada = 0.0
    rendimento_especifico = 0.0
    pr_value = 0.0 # Este agora será o PR ajustado
    co2_ev = 0.0
    receita_ano = 0.0 # Inicialização explícita
    investimento = 0.0 
    payback = float('inf')
    sombreamento_medio_percentual = 0.0 
    qtd_inv = 0
    total_mod = 0
    total_pot = 0.0

    try:
        # Validação de parâmetros numéricos
        module_length = mod_l.get()
        module_width = mod_w.get()
        spacing = espaco.get()
        recess = recuo.get()
        power = potencia.get()

        if not all(isinstance(val, (int, float)) and val > 0 for val in [module_length, module_width, spacing, recess, power]):
            messagebox.showerror("Erro de Parâmetros", "Todos os parâmetros do módulo (comprimento, largura, espaçamento, recuo, potência) devem ser números positivos.")
            return

        # Desativa o botão para evitar cliques múltiplos durante o processamento
        btn_run_optimization.config(state=tk.DISABLED)
        root.update_idletasks() # Força a atualização da UI para mostrar o botão desativado

        # --- Executar Otimização (chama a função do backend_otimizador.py) ---
        saida_gpkg, telhados, modulos = executar_otimizacao(
            geopackage_path=gpkg_path,
            camada=camada,
            mod_l=module_length,
            mod_w=module_width,
            espacamento=spacing,
            recuo=recess,
            potencia=power,
            raster_irradiancia_path=raster_path if raster_path else None
        )

        # --- Verificação de resultados da otimização ---
        if telhados.empty or modulos.empty:
            messagebox.showwarning("Sem Resultados", "A otimização não encontrou áreas válidas para instalar módulos ou o GeoPackage de entrada está vazio. Verifique seus dados e parâmetros.")
            return

        # --- Cálculos de Métricas de Desempenho e Financeiras ---
        # Usa irradiância do raster se disponível e a coluna existir, senão o padrão
        if raster_path and "irr_kwh_m2" in telhados.columns:
            irradiancia_telhados = telhados["irr_kwh_m2"]
        else:
            # Se não houver raster ou a coluna, usa o valor constante para todos os telhados
            irradiancia_telhados = IRRADIANCIA_PADRAO_KWH_M2_ANO

        total_mod = telhados["num_modulos"].sum()
        total_pot = telhados["pot_kWp"].sum()
        
        # CÁLCULO DA PERDA POR SOMBREADO E FATOR DE REDUÇÃO
        fator_reducao_sombreamento = 1.0 # Inicializa como 1.0 (nenhuma redução)
        if raster_path and "_median" in telhados.columns:
            # Certifica-se de que a coluna '_median' existe e contém valores numéricos
            # Substitua NaN por um valor que represente "sem sombra" antes de calcular
            telhados['_median'] = telhados['_median'].fillna(255.0) 
            perda_por_sombreamento_individual = telhados["_median"].apply(calcular_sombreamento_compensado)
            sombreamento_medio_percentual = perda_por_sombreamento_individual.mean()
            fator_reducao_sombreamento = (100 - sombreamento_medio_percentual) / 100.0
            # Debugging print
            print(f"Sombreamento Médio Percentual: {sombreamento_medio_percentual:.2f}%")
            print(f"Fator Redução Sombreamento: {fator_reducao_sombreamento:.2f}")

        # Calcula a energia total gerada, aplicando o PR_BASE E o fator de redução de sombreamento.
        energia_total_gerada = (telhados["pot_kWp"] * irradiancia_telhados * PR_BASE * fator_reducao_sombreamento).sum()
        
        # O rendimento específico é calculado com base na ENERGIA JÁ AJUSTADA
        rendimento_especifico = energia_total_gerada / total_pot if total_pot > 0 else 0

        # O PR_VALUE AGORA REFLETE O PR_BASE AJUSTADO PELO SOMBREADO
        pr_value = PR_BASE * fator_reducao_sombreamento * 100
        # Debugging print
        print(f"PR_BASE: {PR_BASE*100:.2f}%")
        print(f"PR Final (ajustado pelo sombreamento): {pr_value:.2f}%")


        co2_ev = energia_total_gerada * CO2_EMISSION_FACTOR

        receita_ano = energia_total_gerada * TARIFA_ENERGIA_KWH 
        investimento = total_pot * CUSTO_KWP_INSTALADO
        payback = investimento / receita_ano if receita_ano > 0 else float('inf') # Evita divisão por zero
        anos_estimados_payback = max(int(payback) + 5, 10) if payback != float('inf') else 10 # Garante um mínimo de anos para o gráfico

        # Cálculo da energia mensal com base na fração anual
        mensal_gerada = {
            mes: energia_total_gerada * FRACAO_MENSAL_ENERGIA[mes]
            for mes in FRACAO_MENSAL_ENERGIA
        }
             
        qtd_inv = math.ceil(total_mod / MODULOS_POR_INVERSOR) if total_mod > 0 else 0 # Calcula o número de inversores necessários, protege contra total_mod=0

        # --- Geração de Gráficos e PDF ---
        pasta_saida = os.path.dirname(saida_gpkg)
        os.makedirs(pasta_saida, exist_ok=True) # Garante que a pasta de saída exista

        caminho_grafico_mensal = salvar_grafico_mensal(mensal_gerada, pasta_saida)
        caminho_grafico_payback = salvar_grafico_payback(investimento, receita_ano, anos_estimados_payback, pasta_saida)
        
        # Exemplo de consumo fixo mensal para gráfico comparativo (pode ser ajustado ou vir de uma entrada do usuário)
        consumo_fixo_mensal_exemplo = {
            "Jan": 300, "Fev": 300, "Mar": 300, "Abr": 300,
            "Mai": 300, "Jun": 300, "Jul": 300, "Ago": 300,
            "Set": 300, "Out": 300, "Nov": 300, "Dez": 300
        }
        caminho_grafico_comparado = salvar_grafico_mensal_comparado(mensal_gerada, consumo_fixo_mensal_exemplo, pasta_saida)

        caminho_pdf = os.path.join(pasta_saida, "relatorio_tecnico_fotovoltaico.pdf")
        gerar_pdf_relatorio(
            caminho_pdf, total_pot, energia_total_gerada, rendimento_especifico, pr_value, total_mod, co2_ev,
            caminho_grafico_mensal,
            sombreamento_medio_percentual=sombreamento_medio_percentual,
            caminho_grafico_payback=caminho_grafico_payback,
            caminho_grafico_comparado=caminho_grafico_comparado,
            investimento_total=investimento,
            receita_ano=receita_ano, # <<< Passando a variável corretamente
            payback_anos=payback,
            inversores_necessarios=qtd_inv
        )

        # --- Exibição de Resultados na Interface ---
        resumo_texto = f"""
📄 **Relatório Técnico do Sistema Fotovoltaico**

* **Painel:** 585 Wp mono, corrente ~13,9 A
* **Inversor:** Growatt 3 kW, suporta até {MODULOS_POR_INVERSOR} módulos/inversor, Wi-Fi, AFCI
* **Potência total instalada:** {total_pot:.2f} kWp
* **Energia estimada anual:** {energia_total_gerada:,.0f} kWh
* **Rendimento específico:** {rendimento_especifico:,.2f} kWh/kWp
* **PR estimado:** {pr_value:.2f} %
* **Módulos instalados:** {int(total_mod)}
* **CO₂ evitado:** {co2_ev:,.0f} kg/ano
* **Investimento estimado:** R$ {investimento:,.2f}
* **Receita anual estimada:** R$ {receita_ano:,.2f}
"""
        if payback != float('inf'):
            resumo_texto += f"* **Payback estimado:** {payback:.1f} anos\n"
        else:
            resumo_texto += "* **Payback estimado:** Não aplicável (receita anual zero)\n"
            
        resumo_texto += f"""* **Inversores necessários:** {qtd_inv}
"""
        if sombreamento_medio_percentual is not None and sombreamento_medio_percentual > 0:
            resumo_texto += f"* **Perda média de rendimento por sombreamento (Atenuada):** {sombreamento_medio_percentual:.2f} %\n"

        resumo_texto += f"""
📁 **Arquivos Gerados:**
* GeoPackage de saída: `{os.path.basename(saida_gpkg)}`
* Gráfico de energia mensal: `{os.path.basename(caminho_grafico_mensal)}`
* Gráfico de payback: `{os.path.basename(caminho_grafico_payback)}`
* Gráfico comparativo mensal: `{os.path.basename(caminho_grafico_comparado)}`
* Relatório PDF: `{os.path.basename(caminho_pdf)}`
"""
        messagebox.showinfo("Análise Concluída", resumo_texto)

        # --- Opção de Visualizar Mapa Interativo ---
        if messagebox.askyesno("Visualização", "Deseja visualizar o mapa interativo com os resultados?"):
            exibir_mapa_interativo(telhados, modulos) # <<< CORRIGIDO: nome da função

    except Exception as e:
        messagebox.showerror("Erro", f"Ocorreu um erro durante a otimização ou geração de relatórios: {e}\nPor favor, verifique suas entradas e tente novamente.")
        print(f"Detalhes do erro: {e}") # Para ver o erro no console
    finally:
        # Reativa o botão independentemente do sucesso ou falha
        btn_run_optimization.config(state=tk.NORMAL)


# --- Configuração da Janela Principal Tkinter ---
root = ThemedTk(theme="arc") # Escolha um tema de sua preferência (ex: 'arc', 'plastik', 'breeze')
root.title("Otimizador Fotovoltaico")
root.geometry("600x750") # Ajusta o tamanho da janela

# Frame principal com padding para melhor layout
frame = ttk.Frame(root, padding=20)
frame.pack(fill=tk.BOTH, expand=True)

# Informações técnicas gerais do sistema fotovoltaico
info_text = (
    "**[INFO TÉCNICA DO SISTEMA]**\n"
    "Painel: 585 Wp Mono - Voc: 50 V, Isc: 13,9 A\n"
    f"Inversor: Growatt 3kW - 2 MPPT, suporta até {MODULOS_POR_INVERSOR} módulos/inversor, Wi-Fi, AFCI\n"
    f"Custo médio módulo: R$ {CUSTO_MODULO_UNITARIO:,.2f}, inversor R$ {CUSTO_INVERSOR_UNITARIO:,.2f}\n"
    "Estrutura, cabos e conectores conforme kits estimados proporcionalmente\n"
    "Otimização para máxima geração de energia e melhor custo-benefício\n"
)
# Usando um widget Label para exibir as informações
info_label = ttk.Label(frame, text=info_text, justify=tk.LEFT, font=("TkDefaultFont", 9))
info_label.pack(pady=10, anchor=tk.W)

# --- Seção de Seleção de Arquivos ---
ttk.Label(frame, text="**1. Selecione o GeoPackage (.gpkg) com os telhados:**", font=("TkDefaultFont", 9, "bold")).pack(anchor=tk.W, pady=(10,0))
entry_gpkg = ttk.Entry(frame, width=70)
entry_gpkg.pack(pady=2)
ttk.Button(frame, text="Selecionar GeoPackage", command=selecionar_arquivo_gpkg).pack(pady=2)

ttk.Label(frame, text="**2. Selecione o raster de irradiância (opcional, .tif):**", font=("TkDefaultFont", 9, "bold")).pack(anchor=tk.W, pady=(10,0))
entry_raster = ttk.Entry(frame, width=70)
entry_raster.pack(pady=2)
ttk.Button(frame, text="Selecionar Raster", command=selecionar_raster).pack(pady=2)

ttk.Label(frame, text="**3. Nome da camada dos telhados no GeoPackage:**", font=("TkDefaultFont", 9, "bold")).pack(anchor=tk.W, pady=(10,0))
entry_camada = ttk.Entry(frame, width=30)
entry_camada.insert(0, "telhados") # Valor padrão da camada
entry_camada.pack(pady=2)

# --- Seção de Parâmetros do Módulo e Espaçamento ---
# Variáveis de controle para os parâmetros numéricos, inicializadas com valores razoáveis
mod_l = DoubleVar(value=1.94) # Comprimento do módulo em metros
mod_w = DoubleVar(value=0.99) # Largura do módulo em metros
espaco = DoubleVar(value=0.5) # Espaçamento entre módulos em metros
recuo = DoubleVar(value=0.3) # Recuo lateral da borda do telhado em metros
potencia = DoubleVar(value=0.585) # Potência por módulo em kWp (585 Wp = 0.585 kWp)

frame_params = ttk.LabelFrame(frame, text="**4. Parâmetros do Módulo (m) e Otimização (m)**", padding=10)
frame_params.pack(pady=15, fill=tk.X)

# Grid para organizar os campos de entrada de parâmetros
frame_params.columnconfigure(0, weight=1)
frame_params.columnconfigure(1, weight=1)

ttk.Label(frame_params, text="Comprimento módulo (m):").grid(row=0, column=0, sticky=tk.W, padx=5, pady=2)
ttk.Entry(frame_params, textvariable=mod_l).grid(row=0, column=1, padx=5, pady=2, sticky=tk.EW)

ttk.Label(frame_params, text="Largura módulo (m):").grid(row=1, column=0, sticky=tk.W, padx=5, pady=2)
ttk.Entry(frame_params, textvariable=mod_w).grid(row=1, column=1, padx=5, pady=2, sticky=tk.EW)

ttk.Label(frame_params, text="Espaçamento entre módulos (m):").grid(row=2, column=0, sticky=tk.W, padx=5, pady=2)
ttk.Entry(frame_params, textvariable=espaco).grid(row=2, column=1, padx=5, pady=2, sticky=tk.EW)

ttk.Label(frame_params, text="Recuo lateral dos módulos (m):").grid(row=3, column=0, sticky=tk.W, padx=5, pady=2)
ttk.Entry(frame_params, textvariable=recuo).grid(row=3, column=1, padx=5, pady=2, sticky=tk.EW)

ttk.Label(frame_params, text="Potência por módulo (kWp):").grid(row=4, column=0, sticky=tk.W, padx=5, pady=2)
ttk.Entry(frame_params, textvariable=potencia).grid(row=4, column=1, padx=5, pady=2, sticky=tk.EW)

# --- Botão de Execução ---
btn_run_optimization = ttk.Button(frame, text="Executar Otimização e Gerar Relatório", command=rodar_otimizacao)
btn_run_optimization.pack(pady=20)

# Inicia o loop principal da interface
root.mainloop()