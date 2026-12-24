"""Robô que cria as máquinas GRATUITAS da Oracle (Always Free, São Paulo).

Por que existe: a região de São Paulo vive sem vaga ("Out of host capacity"). Este script tenta criar
cada máquina que ainda falta; o GitHub Actions (ou a tarefa "FlorestOracleRobo") o roda a cada 5 min
até dar certo. Quando uma máquina liga, grava o IP, avisa e segue tentando as que faltam; quando
todas existem, o robô se desliga.

Alvos (dono, 24/12/2026: "tem que tentar todas as opções possíveis"):
- florest-web: ARM A1, 2 OCPU / 12 GB e, sem vaga, 1 OCPU / 6 GB. Disco de 100 GB. Em 2026 a Oracle
  baixou o grátis do A1 para 2 OCPU / 12 GB em conta Free Tier; 4 / 24 saiu da lista porque a conta
  recusa (LimitExceeded) e a chamada gasta a cota de pedidos.
- nota-direta: micro x86 (VM.Standard.E2.1.Micro, 1 GB), disco de 50 GB, para o servidor do Nota Direta.

A Oracle limita os pedidos de criação por conta ("429 TooManyRequests"). Dois pedidos seguidos fazem
o segundo voltar 429 sem a Oracle sequer olhar a vaga: por isso há uma pausa entre os pedidos, e 429
é registrado como "pedido recusado por excesso", nunca como "sem vaga".
Rede liberando só 22, 80 e 443. Histórico: robo.log ao lado deste arquivo.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import oci

AQUI = Path(__file__).resolve().parent
LOG = AQUI / 'robo.log'
TAREFA = 'FlorestOracleRobo'
CHAVE_SSH = Path.home() / '.ssh' / 'forest_oracle.pub'
CHAVE_SSH_ND = Path.home() / '.ssh' / 'notadireta_oracle.pub'
# Contra a recuperação de máquina "ociosa" (CPU, rede E memória < 20% por 7 dias) o serviço `lastro`
# do docker-compose do Florest segura 25% da memória e ~22% da CPU, seja qual for o tamanho que sair.
ALVOS = (
    dict(nome='florest-web', forma='VM.Standard.A1.Flex', tamanhos=((2, 12), (1, 6)), disco_gb=100,
         chave=CHAVE_SSH, registro=AQUI / 'vm.json',
         titulo='Máquina Oracle criada — publicar o Florest Web',
         proximo='ligar o PC e pedir ao Claude para publicar o Florest Web nela (`infra/oracle/publicar.sh`)'),
    dict(nome='nota-direta', forma='VM.Standard.E2.1.Micro', tamanhos=(None,), disco_gb=50,
         chave=CHAVE_SSH_ND, registro=AQUI / 'vm-nota-direta.json',
         titulo='Máquina Oracle criada — servidor do Nota Direta',
         proximo='ligar o PC e pedir ao Claude para instalar o servidor do Nota Direta nela'),
)
PAUSA_ENTRE_PEDIDOS = 75  # segundos; medido em 24/12/2026: com 45 s ainda vinha 429 em metade dos pedidos
TENTATIVAS_429 = 2
# No GitHub Actions (repositório público): o registro da execução é público — nada de OCID nele; ao
# conseguir, abre um aviso (issue, que vira e-mail para o dono) e, com tudo criado, desliga o workflow.
NO_GITHUB = os.environ.get('ROBO_CI') == '1'
PORTAS = (22, 80, 443)

_ultimo_pedido = 0.0


def registrar(texto: str) -> None:
    linha = f'{datetime.now():%Y-%m-%d %H:%M:%S}  {texto}'
    with LOG.open('a', encoding='utf-8') as f:
        f.write(linha + '\n')
    print(linha, flush=True)


def achar(lista, nome):
    return next((x for x in lista if x.display_name == nome and getattr(x, 'lifecycle_state', '') not in
                 ('TERMINATED', 'TERMINATING', 'DELETED')), None)


def garantir_rede(vcn_cli, comp: str) -> str:
    """VCN + internet gateway + rota + regras (22/80/443) + sub-rede pública. Idempotente."""
    vcn = achar(vcn_cli.list_vcns(comp).data, 'florest-vcn')
    if not vcn:
        vcn = vcn_cli.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=comp, display_name='florest-vcn', cidr_blocks=['10.0.0.0/16'], dns_label='florest')).data
        oci.wait_until(vcn_cli, vcn_cli.get_vcn(vcn.id), 'lifecycle_state', 'AVAILABLE')
        registrar('rede florest-vcn criada')
    igw = achar(vcn_cli.list_internet_gateways(comp, vcn_id=vcn.id).data, 'florest-igw')
    if not igw:
        igw = vcn_cli.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
            compartment_id=comp, vcn_id=vcn.id, display_name='florest-igw', is_enabled=True)).data
        oci.wait_until(vcn_cli, vcn_cli.get_internet_gateway(igw.id), 'lifecycle_state', 'AVAILABLE')
    vcn_cli.update_route_table(vcn.default_route_table_id, oci.core.models.UpdateRouteTableDetails(route_rules=[
        oci.core.models.RouteRule(destination='0.0.0.0/0', destination_type='CIDR_BLOCK', network_entity_id=igw.id)]))
    entrada = [oci.core.models.IngressSecurityRule(protocol='6', source='0.0.0.0/0',
                                                   tcp_options=oci.core.models.TcpOptions(
                                                       destination_port_range=oci.core.models.PortRange(min=p, max=p)))
               for p in PORTAS]
    saida = [oci.core.models.EgressSecurityRule(protocol='all', destination='0.0.0.0/0')]
    vcn_cli.update_security_list(vcn.default_security_list_id, oci.core.models.UpdateSecurityListDetails(
        ingress_security_rules=entrada, egress_security_rules=saida))
    sub = achar(vcn_cli.list_subnets(comp, vcn_id=vcn.id).data, 'florest-publica')
    if not sub:
        sub = vcn_cli.create_subnet(oci.core.models.CreateSubnetDetails(
            compartment_id=comp, vcn_id=vcn.id, display_name='florest-publica', cidr_block='10.0.0.0/24',
            dns_label='publica', route_table_id=vcn.default_route_table_id,
            security_list_ids=[vcn.default_security_list_id])).data
        oci.wait_until(vcn_cli, vcn_cli.get_subnet(sub.id), 'lifecycle_state', 'AVAILABLE')
        registrar('sub-rede pública criada')
    return sub.id


def imagem_ubuntu(comp_cli, comp: str, forma: str) -> str:
    """Ubuntu 24.04 mais recente que serve na forma pedida (ARM para A1, x86 para a micro)."""
    imgs = comp_cli.list_images(comp, operating_system='Canonical Ubuntu', operating_system_version='24.04',
                                shape=forma, sort_by='TIMECREATED', sort_order='DESC').data
    if not imgs:
        raise RuntimeError(f'nenhuma imagem Ubuntu 24.04 encontrada para {forma}')
    completas = [i for i in imgs if 'Minimal' not in i.display_name]
    return (completas or imgs)[0].id


def ip_publico(comp_cli, vcn_cli, comp: str, inst_id: str) -> str | None:
    for anexo in comp_cli.list_vnic_attachments(comp, instance_id=inst_id).data:
        vnic = vcn_cli.get_vnic(anexo.vnic_id).data
        if vnic.public_ip:
            return vnic.public_ip
    return None


def descricao(tamanho) -> str:
    return 'micro (1 GB)' if tamanho is None else f'{tamanho[0]} OCPU/{tamanho[1]} GB'


def avisar(alvo: dict, ip: str | None, tam: str) -> None:
    """Uma máquina ligou: abre o aviso (uma vez só) para o dono receber por e-mail."""
    if not NO_GITHUB:
        return
    ja = subprocess.run(['gh', 'issue', 'list', '--state', 'all', '--search', f'"{alvo["titulo"]}" in:title',
                         '--json', 'number', '--jq', 'length'], capture_output=True, text=True)
    if ja.returncode == 0 and ja.stdout.strip() not in ('', '0'):
        return
    corpo = (f'A máquina `{alvo["nome"]}` da Oracle ({tam}, São Paulo) foi criada e está ligada.\n\n'
             f'IP: `{ip}`\n\nPróximo passo: {alvo["proximo"]}.')
    subprocess.run(['gh', 'issue', 'create', '--title', alvo['titulo'], '--body', corpo], check=False)


def encerrar_robo() -> None:
    """Todas as máquinas existem: o robô para de tentar (tarefa do Windows ou workflow do GitHub)."""
    registrar('todas as máquinas existem — robô encerrado')
    if NO_GITHUB:
        subprocess.run(['gh', 'workflow', 'disable', 'robo-oracle.yml'], check=False)
    else:
        subprocess.run(['schtasks', '/Delete', '/TN', TAREFA, '/F'], capture_output=True)


def pedir(comp_cli, detalhes):
    """Um pedido de criação, respeitando a pausa que a Oracle exige entre pedidos da mesma conta."""
    global _ultimo_pedido
    falta = PAUSA_ENTRE_PEDIDOS - (time.time() - _ultimo_pedido)
    if falta > 0:
        time.sleep(falta)
    try:
        return comp_cli.launch_instance(detalhes).data
    finally:
        _ultimo_pedido = time.time()


def tentar(alvo: dict, comp_cli, vcn_cli, comp: str, sub: str, ads: list[str]) -> str:
    """Tenta criar a máquina do alvo. Devolve 'criada', 'sem vaga' ou 'erro'."""
    chave = alvo['chave'] if alvo['chave'].exists() else CHAVE_SSH
    img = imagem_ubuntu(comp_cli, comp, alvo['forma'])
    resultado = 'sem vaga'
    for ad in ads:
        for tamanho in alvo['tamanhos']:
            tam = descricao(tamanho)
            campos = dict(
                compartment_id=comp, display_name=alvo['nome'], shape=alvo['forma'], availability_domain=ad,
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=img, boot_volume_size_in_gbs=alvo['disco_gb']),
                create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=sub, assign_public_ip=True),
                metadata={'ssh_authorized_keys': chave.read_text(encoding='utf-8').strip()},
            )
            if tamanho is not None:
                campos['shape_config'] = oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=tamanho[0], memory_in_gbs=tamanho[1])
            inst = None
            for vez in range(1, TENTATIVAS_429 + 1):
                try:
                    inst = pedir(comp_cli, oci.core.models.LaunchInstanceDetails(**campos))
                    break
                except oci.exceptions.ServiceError as e:
                    if e.status == 429:
                        registrar(f'{alvo["nome"]} {tam}: pedido recusado por excesso (429), a Oracle nem olhou '
                                  f'a vaga — tentativa {vez} de {TENTATIVAS_429}')
                        continue
                    if e.status == 500 or 'capacity' in str(e.message).lower():
                        registrar(f'{alvo["nome"]} {tam}: sem vaga em {ad} ({e.status} {e.code})')
                        break
                    if e.code == 'LimitExceeded':
                        registrar(f'{alvo["nome"]} {tam}: acima do limite da conta em {ad}')
                        break
                    registrar(f'ERRO ao criar {alvo["nome"]} {tam} em {ad}: {e.status} {e.code}'
                              + ('' if NO_GITHUB else f' {e.message}'))
                    resultado = 'erro'
                    break
            if inst is None:
                continue
            registrar(f'MÁQUINA CRIADA: {alvo["nome"]} ({tam}) em {ad}'
                      + ('' if NO_GITHUB else f': {inst.id}') + ' — esperando ligar')
            for _ in range(60):
                time.sleep(10)
                if comp_cli.get_instance(inst.id).data.lifecycle_state == 'RUNNING':
                    break
            ip = ip_publico(comp_cli, vcn_cli, comp, inst.id)
            alvo['registro'].write_text(json.dumps({'id': inst.id, 'ip': ip, 'ad': ad, 'forma': alvo['forma'],
                                                    'tamanho': tam}, indent=1), encoding='utf-8')
            registrar(f'{alvo["nome"]} ligada, IP {ip}')
            avisar(alvo, ip, tam)
            return 'criada'
    return resultado


def main() -> int:
    cfg = oci.config.from_file()
    comp = cfg['tenancy']
    comp_cli, vcn_cli = oci.core.ComputeClient(cfg), oci.core.VirtualNetworkClient(cfg)
    ident = oci.identity.IdentityClient(cfg)

    instancias = comp_cli.list_instances(comp).data
    faltam, ligando = [], False
    for alvo in ALVOS:
        existente = achar(instancias, alvo['nome'])
        if not existente:
            faltam.append(alvo)
            continue
        ip = ip_publico(comp_cli, vcn_cli, comp, existente.id) if existente.lifecycle_state == 'RUNNING' else None
        if not ip:
            registrar(f'{alvo["nome"]} existe, estado {existente.lifecycle_state}; confiro de novo na próxima volta')
            ligando = True
            continue
        sc = existente.shape_config
        tam = ('micro (1 GB)' if existente.shape.endswith('Micro') or not sc
               else f'{int(sc.ocpus)} OCPU/{int(sc.memory_in_gbs)} GB')
        alvo['registro'].write_text(json.dumps({'id': existente.id, 'ip': ip, 'estado': existente.lifecycle_state,
                                                'forma': existente.shape, 'tamanho': tam}, indent=1),
                                    encoding='utf-8')
        avisar(alvo, ip, tam)
    if not faltam:
        if ligando:
            return 1
        encerrar_robo()
        return 0

    sub = garantir_rede(vcn_cli, comp)
    ads = [a.name for a in ident.list_availability_domains(comp).data]
    resultados = [tentar(alvo, comp_cli, vcn_cli, comp, sub, ads) for alvo in faltam]
    ainda = [a['nome'] for a, r in zip(faltam, resultados) if r != 'criada']
    if not ainda:
        if ligando:
            return 1
        encerrar_robo()
        return 0
    if 'erro' in resultados and 'criada' not in resultados:
        return 3
    registrar('ainda falta: ' + ', '.join(ainda) + ' — tento de novo em 5 min')
    return 2


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 — a tarefa roda sem janela: o motivo tem que ir para o histórico
        registrar(f'ERRO inesperado: {type(e).__name__}' + ('' if NO_GITHUB else f': {e}'))
        sys.exit(4)
