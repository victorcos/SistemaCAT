using Cat.Dominio.Lote;

namespace Cat.Dominio.Testes;

public sealed class TiposDeArquivoTestes
{
    // `ficha3_anterior` entrou em 26/11/2026 e esta lista ficou em oito: o
    // teste quebrou ali e só apareceu agora, na primeira integração depois.
    // A lista é a ordem de `TiposDeArquivo.Todos`, não alfabética.
    [Fact]
    public void So_nove_tipos_alimentam_a_cat() =>
        Assert.Equal(["sped_icms_ipi", "xml_nfe", "xml_cancelamento", "xml_compactado", "gerencial_movimento",
                "gerencial_sem_st", "gerencial_inventario", "lista_de_canceladas", "ficha3_anterior"],
            TiposDeArquivo.Todos.Where(t => t.AlimentaACat).Select(t => t.Valor));

    [Fact]
    public void Movimento_sem_st_e_do_icms_e_do_grupo_gerencial()
    {
        var t = TiposDeArquivo.Buscar("gerencial_sem_st");
        Assert.Equal("gerencial", t.Grupo);
        Assert.Equal("Relatório de movimento sem ICMS-ST", t.Rotulo);
        Assert.True(t.AlimentaACat);
    }

    [Theory]
    [InlineData("sped_contribuicoes", "sped", "EFD Contribuições")]
    [InlineData("xml_outro", "xml", "XML de outro documento")]
    [InlineData("gerencial_resumo", "gerencial", "Resumo por produto")]
    [InlineData("compactado", "compactado", "Compactado")]
    [InlineData("nao_baixado", "outro", "Não baixado do OneDrive")]
    public void Grupo_e_rotulo(string valor, string grupo, string rotulo)
    {
        var t = TiposDeArquivo.Buscar(valor);
        Assert.Equal(grupo, t.Grupo);
        Assert.Equal(rotulo, t.Rotulo);
    }

    [Fact]
    public void Tipo_que_o_motor_criar_depois_aparece_como_nao_reconhecido()
    {
        var t = TiposDeArquivo.Buscar("sped_do_futuro");
        Assert.Equal("desconhecido", t.Valor);
        Assert.False(t.AlimentaACat);
    }
}
