from flask import Flask, render_template, request, jsonify, flash
import os
import json
import requests
import pyodbc
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY')

# Azure Key Vault configuration
KEY_VAULT_NAME = "mprkv2024az"
KV_URI = f"https://{KEY_VAULT_NAME}.vault.azure.net"

def get_correios_auth_token():
    """Retrieves the base authentication token from Azure Key Vault.

    This function authenticates with Azure using DefaultAzureCredential and
    fetches the secret named "CorreiosAuthToken" from the specified Key Vault.

    Returns:
        str: The authentication token if found, otherwise None.
    """
    try:
        credential = DefaultAzureCredential()
        client = SecretClient(vault_url=KV_URI, credential=credential)
        return client.get_secret("CorreiosAuthToken").value
    except Exception as e:
        print(f"Error retrieving secret from Key Vault: {e}")
        return None

def refresh_correios_token():
    """Refreshes the Correios API token and stores it as an environment variable.

    This function sends a POST request to the Correios authentication endpoint
    to get a new API token. If successful, it stores the token in the
    `CORREIOS_TOKEN` environment variable.

    Returns:
        str: The new token if the refresh is successful, otherwise None.
    """
    url = "https://api.correios.com.br/token/v1/autentica/contrato"
    auth_token = get_correios_auth_token()
    
    if not auth_token:
        print("Failed to retrieve authentication token from Key Vault")
        return None
        
    headers = {
        'accept': 'application/json',
        'Content-Type': 'application/json',
        'Authorization': auth_token
    }
    data = {
        "numero": "9912373734",
        "dr": 72
    }

    try:
        response = requests.post(url, headers=headers, data=json.dumps(data))
        response.raise_for_status()
        response_json = response.json()

        new_token = response_json.get('token')

        if new_token is None:
            print(f"Unexpected API response: {response_json}")
            raise ValueError("API did not return a token in the 'token' field.")

        os.environ['CORREIOS_TOKEN'] = new_token
        print("Token refreshed successfully!")
        return new_token

    except requests.exceptions.RequestException as e:
        print(f"Error refreshing token: {e}")
        return None

def get_db_connection():
    """Establishes a connection to the SQL Server database.

    Connection parameters are retrieved from environment variables. If they are
    not set, it falls back to default values.

    Returns:
        pyodbc.Connection: A database connection object if successful, otherwise None.
    """
    try:
        # Database connection details
        db_server = os.environ.get("DB_SERVER")
        db_name = os.environ.get("DB_NAME")
        db_user = os.environ.get("DB_USER")
        db_password = os.environ.get("DB_PASSWORD")

        conn_str = (
            f"Driver={{ODBC Driver 18 for SQL Server}};"
            f"Server={db_server};"
            f"Database={db_name};"
            f"Uid={db_user};"
            f"Pwd={db_password};"
            f"Encrypt=yes;"
            f"TrustServerCertificate=yes;"
            f"Connection Timeout=30;"
        )

        conn = pyodbc.connect(conn_str, autocommit=True)
        return conn
    except Exception as e:
        print(f"Database connection error: {e}")
        return None

def get_order_details(order_number):
    """
    EXPLICANDO: Esta função faz o 'Raio-X' completo do pedido.
    Busca o cabecalho (cliente, endereco, canal), os itens com nome e preco,
    e as medidas fisicas para calculo de cubagem.
    """
    conn = get_db_connection()
    if not conn:
        return None
        
    try:
        cursor = conn.cursor()
        
        # 1. Busca o Cabecalho Completo do Pedido
        header_q = """
            SELECT TOP 1
                DestCep, DestNome, DestEndereco, DestBairro,
                DestMunicipio, DestEstado, DestTelefone,
                DataVenda, ValorPedido, Canal, Transportadora, NumeroDoPedido
            FROM PedidosDisponiveis
            WHERE NumeroDoPedido = ?
        """
        cursor.execute(header_q, (order_number,))
        header = cursor.fetchone()
        if not header:
            return None
        
        target_cep   = str(header[0] or '').replace('-', '').strip().zfill(8)
        dest_nome    = str(header[1] or 'N/A')
        dest_end     = str(header[2] or '')
        dest_bairro  = str(header[3] or '')
        dest_cidade  = str(header[4] or '')
        dest_uf      = str(header[5] or '')
        dest_tel     = str(header[6] or '')
        data_venda   = str(header[7] or '')[:10]   # Corta a hora
        valor_pedido = float(header[8] or 0)
        canal        = str(header[9] or '')
        transportadora_erp = str(header[10] or 'Nao definida')
        
        # 2. Busca Itens com nome, classe, preco e medidas fisicas
        items_q = """
            SELECT
                i.CodigoProduto,
                i.NomeProduto,
                i.Quantidade,
                i.PrecoUnitarioLiquido,
                i.Classe,
                p.Peso, p.Altura, p.Largura, p.Comprimento,
                c.Categorias
            FROM PedidosDisponiveis h
            JOIN PedidosDisponiveisItens i ON h.CodigoPedidoAbacos = i.CodigoPedidoAbacos
            LEFT JOIN ProdutosDisponiveisResult p ON i.CodigoProduto = p.CodigoProduto
            LEFT JOIN vw_ProdutosComCategorias c ON i.CodigoProduto = c.CodigoProduto
            WHERE h.NumeroDoPedido = ?
        """
        cursor.execute(items_q, (order_number,))
        rows = cursor.fetchall()
        
        # EXPLICANDO: Acumulamos peso e volume de TODOS os itens * quantidade.
        total_weight_real = 0.0
        total_volume_cm3  = 0.0
        max_length        = 0.0
        max_sum_dims      = 0.0
        is_big            = False
        item_list         = []

        for row in rows:
            sku      = str(row[0] or '')
            nome     = str(row[1] or 'Produto sem nome')
            qtd      = float(row[2] or 1)
            preco    = float(row[3] or 0)
            classe   = str(row[4] or '').upper()
            peso     = float(row[5] or 0)
            altura   = float(row[6] or 0)
            largura  = float(row[7] or 0)
            comp     = float(row[8] or 0)
            cats     = str(row[9] or '').upper()

            total_weight_real += peso * qtd
            total_volume_cm3  += comp * largura * altura * qtd
            max_length         = max(max_length, comp, altura, largura)
            max_sum_dims       = max(max_sum_dims, comp + altura + largura)

            # Verifica BIG tanto na categoria quanto na Classe do item
            if 'BIG' in cats or 'BIG' in classe or 'GIGANTE' in cats:
                is_big = True

            item_list.append({
                'sku':      sku,
                'nome':     nome,
                'qty':      int(qtd),
                'preco':    round(preco, 2),
                'classe':   classe,
                'weight':   peso,
                'altura':   altura,
                'largura':  largura,
                'comp':     comp,
                'category': cats
            })

        # EXPLICANDO: Peso Cubado = volume total / 6000 (regra da industria)
        peso_cubado   = round(total_volume_cm3 / 6000, 2)
        peso_cobranca = round(max(total_weight_real, peso_cubado), 2)

        return {
            'cep':               target_cep,
            'dest_nome':         dest_nome,
            'dest_endereco':     f"{dest_end}, {dest_bairro}",
            'dest_cidade':       f"{dest_cidade} - {dest_uf}",
            'dest_telefone':     dest_tel,
            'data_venda':        data_venda,
            'valor_pedido':      round(valor_pedido, 2),
            'canal':             canal,
            'transportadora_erp': transportadora_erp,
            'total_weight':      round(total_weight_real, 2),
            'peso_cubado':       peso_cubado,
            'peso_cobranca':     peso_cobranca,
            'max_length':        round(max_length, 2),
            'max_sum_dims':      round(max_sum_dims, 2),
            'is_big':            is_big,
            'items':             item_list
        }

    except Exception as e:
        print(f"Error fetching order details: {e}")
        return None
    finally:
        conn.close()

def apply_carrier_rules(carriers, order_info):
    """
    EXPLICANDO: Aplica as regras do arquivo rules.json para filtrar transportadoras.
    Se um item for 'BIG', os Correios sao marcados como 'Bloqueado'.
    """
    try:
        rules_path = os.path.join(app.root_path, 'config', 'carrier_rules.json')
        with open(rules_path, 'r', encoding='utf-8') as f:
            rules = json.load(f)
            
        enriched_carriers = []
        for c in carriers:
            c_name = c['transportador'].upper()
            rule = rules.get(c_name)
            
            status = 'Recomendado'
            reason = ''
            
            if rule:
                limite_peso = rule.get('max_weight_kg', 9999)
                limite_dim  = rule.get('max_length_cm', 9999)
                limite_soma = rule.get('max_item_sum_dims_cm', 9999)

                # Validacao de Categoria BIG
                if order_info['is_big'] and rule.get('forbidden_categories'):
                    status = 'Bloqueado'
                    reason = 'Possui item de categoria "BIG"'

                # Validacao de Peso de Cobranca (real vs cubado, o maior)
                elif order_info['peso_cobranca'] > limite_peso:
                    status = 'Bloqueado'
                    reason = (f"Peso de cobranca ({order_info['peso_cobranca']}kg) "
                              f"excede o limite de {limite_peso}kg")

                # Validacao de Dimensao maxima individual
                elif order_info['max_length'] > limite_dim:
                    status = 'Bloqueado'
                    reason = (f"Dimensao ({order_info['max_length']}cm) "
                              f"excede o limite de {limite_dim}cm")

                # Validacao da soma das dimensoes (C+L+A) do maior item
                elif order_info.get('max_sum_dims', 0) > limite_soma:
                    status = 'Bloqueado'
                    reason = (f"Soma das dimensoes ({order_info['max_sum_dims']}cm) "
                              f"excede o limite de {limite_soma}cm")
            
            c['status'] = status
            c['reason'] = reason
            enriched_carriers.append(c)
            
        return enriched_carriers
    except Exception as e:
        print(f"Error applying rules: {e}")
        return carriers

def search_cep_db(cep):
    """Searches for transportation information in the database by CEP.

    Args:
        cep (str): The CEP (postal code) to search for. It will be padded with
                   leading zeros to 8 digits.

    Returns:
        list[dict] | None: A list of dictionaries, where each dictionary
        represents a transport provider found for the CEP. Returns None if
        a database connection error occurs.
    """
    cep = cep.zfill(8)
    
    conn = get_db_connection()
    if not conn:
        return None
    
    try:
        cursor = conn.cursor()
        # EXPLICANDO: Usamos GROUP BY para garantir que cada transportadora apareça apenas uma vez
        # na lista, mas pegamos um exemplo de faixa (MIN/MAX) para mostrar na UI.
        query = """
            SELECT 
                Transportador, 
                MIN(CepInicial) as CepInicial, 
                MAX(CepFinal) as CepFinal, 
                MAX(CASE WHEN Cidade <> 'N/A' THEN Cidade ELSE NULL END) as Cidade, 
                MAX(UF) as UF
            FROM TransportTable 
            WHERE ? BETWEEN CepInicial AND CepFinal 
            GROUP BY Transportador
            ORDER BY Transportador ASC
        """
        cursor.execute(query, cep)
        results = cursor.fetchall()
        
        # Convert results to list of dictionaries
        transport_data = []
        for result in results:
            transport_data.append({
                'transportador': result[0],
                'cep_inicial': result[1],
                'cep_final': result[2],
                'cidade': result[3],
                'uf': result[4]
            })
        
        return transport_data
    except Exception as e:
        print(f"Database query error: {e}")
        return None
    finally:
        conn.close()

def search_order_db(order):
    """Searches for order information in the database.

    Args:
        order (str): The order number to search for. It will be padded with
                     leading zeros to 8 digits.

    Returns:
        list[dict] | None: A list of dictionaries containing the destination CEP
        for the order. Returns None if a database connection error occurs.
    """
    # EXPLICANDO: Se for um pedido curto (ex: 123), preenchemos com zeros (00000123).
    # Se já for longo (como Mercado Livre), mantemos como está.
    if len(order) > 0 and len(order) < 8:
        order = order.zfill(8)
    
    conn = get_db_connection()
    if not conn:
        return None
    
    try:
        cursor = conn.cursor()
        # Use TOP 1 to stop scanning as soon as one match is found (faster for large tables)
        query = """
            SELECT TOP 1 
                DestCep, Transportadora, ServicoEntrega, Canal, 
                DestMunicipio, DestEstado, NomeProduto, DataVenda, ValorPedido 
            FROM PedidosDisponiveis 
            WHERE NumeroDoPedido = ?
        """
        cursor.execute(query, order)
        results = cursor.fetchall()
        
        # EXPLICANDO: Fallback para busca parcial (LIKE) caso a busca exata falhe.
        # Útil para lidar com números muito longos ou formatos variados (Mercado Livre).
        if not results:
            print(f"DEBUG: Busca exata falhou para {order}. Tentando LIKE...")
            like_query = query.replace("NumeroDoPedido = ?", "NumeroDoPedido LIKE ?")
            cursor.execute(like_query, f"%{order}%")
            results = cursor.fetchall()
        
        order_data = []
        for result in results:
            order_data.append({
                'cep_dest': result[0],
                'transportadora': result[1],
                'servico': result[2],
                'canal': result[3],
                'municipio': result[4],
                'estado': result[5],
                'produto': result[6],
                'data_venda': result[7],
                'valor': result[8]
            })
        
        return order_data
    except Exception as e:
        print(f"Database query error: {e}")
        return None
    finally:
        conn.close()

def consultar_cep_correios(cep, token):
    """Queries CEP information using the Correios API.

    Args:
        cep (str): The CEP (postal code) to query.
        token (str): The bearer token for API authorization.

    Returns:
        dict | None: A dictionary containing the address information for the
        CEP if found, otherwise None.
    """
    url = f"https://api.correios.com.br/cep/v2/enderecos/{cep}"

    try:
        response = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=15)
        if response.status_code in (401, 403):
            # O token dos Correios vence e o processo fica semanas no ar:
            # renova uma vez e tenta de novo antes de desistir.
            print(f"Correios respondeu {response.status_code}; renovando o token e tentando de novo")
            novo = refresh_correios_token()
            if novo:
                response = requests.get(url, headers={"Authorization": f"Bearer {novo}"}, timeout=15)
        response.raise_for_status()
        return response.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        print(f"Error querying CEP: {e}")
        return None

def validate_carrier_coverage(cep, carrier_name):
    """Checks if a specific carrier handles a given CEP.
    
    Args:
        cep (str): Target CEP.
        carrier_name (str): Name of the carrier to check.
        
    Returns:
        bool: True if coverage exists, False otherwise.
    """
    if not carrier_name:
        return False
        
    cep = str(cep).replace('-', '').replace(' ', '').zfill(8)

    conn = get_db_connection()
    if not conn:
        return False
        
    try:
        cursor = conn.cursor()
        # Simplified check for exact carrier or similar name
        query = """
            SELECT TOP 1 Transportador 
            FROM TransportTable 
            WHERE ? BETWEEN CepInicial AND CepFinal 
            AND Transportador LIKE ?
        """
        cursor.execute(query, (cep, f"%{carrier_name}%"))
        return cursor.fetchone() is not None
    except Exception as e:
        print(f"Validation error: {e}")
        return False
    finally:
        conn.close()

@app.route('/')
def index():
    """Renders the main page of the web application.

    Returns:
        str: The rendered HTML of the index page.
    """
    return render_template('index.html')

@app.route('/search_cep', methods=['POST'])
def search_cep():
    """Handles the AJAX request for searching a CEP in the database.

    Expects a JSON payload with a 'cep' key.

    Returns:
        Response: A JSON response containing the search results or an error message.
    """
    try:
        data = request.get_json()
        cep = data.get('cep', '').strip()
        
        if not cep:
            return jsonify({'error': 'CEP field cannot be empty'}), 400
        
        if len(cep) != 8 or not cep.isdigit():
            return jsonify({'error': 'CEP must be 8 digits'}), 400
        
        results = search_cep_db(cep)
        
        if results is None:
            return jsonify({'error': 'Database connection error'}), 500
        
        if not results:
            return jsonify({'error': 'CEP not found'}), 404
        
        return jsonify({'results': results})
    
    except Exception as e:
        print(f"Error in search_cep: {e}")
        return jsonify({'error': 'Internal server error'}), 500

@app.route('/search_order', methods=['POST'])
def search_order():
    """Handles the AJAX request for searching an order in the database.

    Expects a JSON payload with an 'order' key.

    Returns:
        Response: A JSON response containing the search results or an error message.
    """
    try:
        data = request.get_json()
        order = data.get('order', '').strip()
        
        if not order:
            return jsonify({'error': 'Order field cannot be empty'}), 400
        
        results = search_order_db(order)
        
        if results is None:
            return jsonify({'error': 'Database connection error'}), 500
        
        if not results:
            return jsonify({'error': 'Order not found'}), 404
        
        return jsonify({'results': results})
    
    except Exception as e:
        print(f"Error in search_order: {e}")
        return jsonify({'error': 'Internal server error'}), 500

@app.route('/search_correios', methods=['POST'])
def search_correios():
    """Handles the AJAX request for searching a CEP using the Correios API.

    Expects a JSON payload with a 'cep' key. It will refresh the API token
    if necessary.

    Returns:
        Response: A JSON response containing the address data or an error message.
    """
    try:
        data = request.get_json()
        cep = data.get('cep', '').strip()
        
        if not cep:
            return jsonify({'error': 'CEP field cannot be empty'}), 400
        
        if len(cep) != 8 or not cep.isdigit():
            return jsonify({'error': 'CEP must be 8 digits'}), 400
        
        # Get or refresh token
        token = os.environ.get('CORREIOS_TOKEN')
        if not token:
            print("Token not available. Refreshing...")
            token = refresh_correios_token()
            if token is None:
                return jsonify({'error': 'Could not refresh the Correios token'}), 500
        
        # Query CEP
        dados_cep = consultar_cep_correios(cep, token)
        
        if dados_cep is None:
            return jsonify({'error': 'CEP not found or invalid'}), 404
        
        return jsonify({'results': dados_cep})
    
    except Exception as e:
        print(f"Error in search_correios: {e}")
        return jsonify({'error': 'Internal server error'}), 500

@app.route('/api/unified_search', methods=['POST'])
def unified_search():
    """Smart search that detects if input is CEP or Order.
    Also validates carrier coverage if it's an order.
    """
    try:
        data = request.get_json()
        query = data.get('query', '').strip()
        
        if not query:
            return jsonify({'error': 'Campo de busca vazio'}), 400
            
        # EXPLICANDO: Removemos hífens e espaços para aceitar formatos como '01001-001'
        clean_query = query.replace('-', '').replace(' ', '')
        
        # 1. Detect if it's a CEP (8 digits)
        if len(clean_query) == 8 and clean_query.isdigit():
            query = clean_query # Usa a versão limpa para as consultas
            # Search address (Correios)
            token = os.environ.get('CORREIOS_TOKEN') or refresh_correios_token()
            address = consultar_cep_correios(query, token)
            
            # Search carriers (Internal SQL)
            carriers = search_cep_db(query)
            
            # EXPLICANDO: Tentar API primeiro. Se ela obteve sucesso, a gente remove
            # qualquer 'CORREIOS' antigo que tenha vindo do Banco de Dados e usamos a API.
            # Se a API falhar (address = None), ele vai manter o registro do Banco como redundância!
            if address:
                carriers = [c for c in carriers if 'CORREIOS' not in c['transportador'].upper()]
                carriers.insert(0, {
                    'transportador': 'CORREIOS',
                    'cidade': address.get('localidade', 'N/A'),
                    'uf': address.get('uf', 'N/A'),
                    'cep_inicial': query,
                    'cep_final': query
                })
            
            return jsonify({
                'type': 'cep',
                'address': address,
                'carriers': carriers
            })
            
        # 2. Treat as Order
        order_info = get_order_details(query)
        
        if order_info:
            # Pegamos o CEP que foi descoberto no pedido
            target_cep = order_info['cep']
            
            # 1. Busca endereço
            token = os.environ.get('CORREIOS_TOKEN') or refresh_correios_token()
            address = consultar_cep_correios(target_cep, token)
            
            # 2. Busca transportadoras (SQL)
            raw_carriers = search_cep_db(target_cep)
            
            # 3. Injeta Correios Virtual (API com prioridade sobre o DB)
            if address:
                raw_carriers = [c for c in raw_carriers if 'CORREIOS' not in c['transportador'].upper()]
                raw_carriers.insert(0, {
                    'transportador': 'CORREIOS',
                    'cidade': address.get('localidade', 'N/A'),
                    'uf': address.get('uf', 'N/A'),
                    'cep_inicial': target_cep,
                    'cep_final': target_cep
                })
            
            # 4. APLICA REGRAS INTELIGENTES (Upgrade V2)
            smart_carriers = apply_carrier_rules(raw_carriers, order_info)
            
            return jsonify({
                'type': 'smart_order',
                'order_info': order_info,
                'address': address,
                'carriers': smart_carriers
            })

        # 3. Fallback: Busca pedido simples na tabela de fretes (caso não esteja na tabela de pedidos ainda)
        order_data = search_order_db(query)
        if not order_data:
            return jsonify({'error': 'Nenhum pedido, CEP ou dados de produto encontrados'}), 404
            
        order = order_data[0]
        return jsonify({
            'type': 'order',
            'order': order,
            'message': 'Pedido encontrado, mas sem metadados de produto disponíveis.'
        })
        
    except Exception as e:
        print(f"UI Error: {e}")
        return jsonify({'error': 'Erro interno no servidor'}), 500

@app.route('/health')
def health_check():
    """Health check endpoint for Railway monitoring.

    Verifies DB connectivity in addition to basic liveness.
    Always returns HTTP 200 (healthy or degraded) so Railway
    does not restart the container on transient DB hiccups.

    Returns:
        Response: JSON with 'status' ('healthy'|'degraded') and 'db' field.
    """
    conn = get_db_connection()
    db_ok = conn is not None
    if conn:
        try:
            conn.close()
        except Exception:
            pass
    return jsonify({
        'status': 'healthy' if db_ok else 'degraded',
        'db': 'connected' if db_ok else 'unreachable'
    }), 200

if __name__ == '__main__':
    # Initialize token on startup
    refresh_correios_token()
    app.run(host='0.0.0.0', port=8080, debug=False)
